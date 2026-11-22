# Hivewise M5 Release Implementation Plan (part M5a: Erasure, with the M5 split)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `kb forget --person` erases a person as the spec's Erasure section defines it, every forget answers an erasure report that shows text only for scopes its runner reads, the Slack replies and notifier messages that carried an erased item are deleted or listed, and one erasure test suite proves all of it on every store that exists today.

**Architecture:** M5 is split into three parts; this file plans the first in full and scopes the other two ("The split" and "Later parts (scoped, not planned)").
- **Store.** The `Store` protocol gains eight lookups and deletes that erasure by person needs, and a durable erased-persons set (`is_erased`, `erased_person_ids`, `mark_erased`), on the memory, SQLite and Postgres stores, pinned by the store contract. Every write that would store an erased person's id refuses with `ErasedPerson`, inside its own transaction, on every adapter (ruling R10-1).
- **Core.** A new module, `hivewise_core.erasure`, holds `forget_person` (one write batch, then the re-checks and the rerouting), the report views and the later read of a report's messages. Withdrawal gains one step: every Slack reply the app kept that cites a withdrawn item becomes a `RECALL` outbox row, which the worker's existing `recall_due` deletes.
- **Surfaces.** `POST /v1/items/{id}/forget` answers the report; `POST /v1/persons/{id}/forget` and `GET /v1/items/{id}/erasure` are new; `kb forget --person` and `kb erasure` drive them, locally and in remote mode.

**Tech Stack:** Python 3.12 (uv-managed), the uv workspace, pydantic 2, httpx 0.28.1, httpx2, typer, `mcp>=2.3,<3`, starlette 1.10.0, uvicorn, PyJWT, psycopg 3 + pgvector, pytest, ruff, mypy, all as M4c-2 leaves them. **M5a adds no dependency of any kind, and `uv.lock` does not change.**

What this plan names was verified on 2026-11-21:
- verified 2026-11-21, from the tree at 3df6c97, read from the code: every signature in the Interfaces blocks below; that `Store` has `forget(item_id, *, actor, everyone)` and no `forget_person`; that `kb forget --person` does not exist; that `store.ErasureReport` carries ids and counts only; that `recall_due` deletes any `RECALL` row by its `transport_ref` whatever its kind; that `SlackTransport.name == "slack"` and `ChainTransport` prefixes a ref `slack:<channel>:<ts>`; that `record_answer` writes one audit row per shown citation with `related_id` `<channel>:<ts>` and the asker as `actor`; that `redact._NOT_SECRET` exempts a bare 64-hex run from the `high-entropy` rule, so the MAC half of a sealed value (`session.seal`: unpadded base64url, `.`, 64 lowercase hex) is not masked today.
- verified 2026-11-21, from the tree: `core/tests/test_privacy_redact.py::test_rules_are_ordered_and_labelled` pins the rule labels in order, and `evals/tests/test_privacy_evals.py::test_planted_fixture_covers_every_rule_label` requires a planted row per label; `server/tests/test_server_items.py` compares the forget route's body with an exact `WithdrawalSummary` dict, and `server/tests/test_server_tombstones.py:215` reads its `merged` key; no other test reads the forget body's fields.
- verified 2026-11-21, `git-scm.com/docs/git-push` (through Context7 `/websites/git-scm`): `--force-with-lease=<refname>:<expect>` updates the remote ref only if its current value is `<expect>`; the forms without an explicit expected value "are still experimental" and interact badly with a background `git fetch`. For M5b.
- verified 2026-11-21, `git-scm.com/docs/git-filter-branch` (same source): after a rewrite, `git reflog expire --expire=now --all` then `git gc --prune=now` drop the unreferenced objects; the page itself warns against `git filter-branch` and names `git filter-repo`. For M5b and M5c.
- verified 2026-11-21, `git-scm.com/docs/git-commit-tree` (search result summaries of the page and its mirrors): each `-p` names a parent, and a commit made with no `-p` is a root commit. For M5b.
- verified 2026-11-21, `helm.sh/docs/topics/charts` (through Context7 `/websites/helm_sh`): `Chart.yaml` requires `apiVersion`, `name` and `version`; `apiVersion` "should be `v2` for Helm charts that require at least Helm 3"; `type` is `application` or `library`; `appVersion` should be quoted; `kubeVersion` is a SemVer range; fields outside the list are refused since v3.3.2 (`annotations` holds custom metadata). `helm.sh/docs/chart_best_practices`: values names are camelCase starting lower-case; every PodTemplate declares a selector. `helm template` renders locally with no cluster. For M5c.
- verified 2026-11-21, `kubernetes.io/docs/concepts/workloads/pods/probes` (search result summary): a startup probe holds back liveness and readiness until it succeeds; a failed readiness probe removes the Pod from Service endpoints. For M5c.
- verified 2026-11-21, `docs.github.com/.../setting-repository-visibility` (search result summary): when a repository goes public, "Actions history and logs will be visible to everyone", and anyone can fork it. For M5c.
- verified 2026-11-21, `github.com/gitleaks/gitleaks` (search result summaries): the `git` command scans a repository's whole history through `git log -p`; `detect` and `protect` are deprecated since v8.19.0; the project is MIT-licensed. For M5c.
- verified 2026-11-21, `docs.slack.dev/reference/events/member_joined_channel` (search result summary): the event fires when a user joins a channel, a private one included when the app holds `groups:read` and is a member. Recorded for the carry on later joiners (T8-1), which stays deferred.

**Could not be verified, each decided fail closed:**
- The live pages behind the search summaries above (Helm 4's chart page, the GitHub visibility page, the gitleaks releases page, Slack's event page) were not opened: this session has no page fetch. M5a uses none of them. The M5b and M5c planners re-verify each from the page before relying on it.
- The current Helm release line (the search showed 3.2x and 4.x release listings without dates). M5c pins the version it tests with.
- Whether Slack lets the app's bot token delete each of its own kept replies (a thread reply in a private channel, a direct message) in a live workspace. M4c-1 verified `chat.delete` for the notifier's messages. A reply Slack refuses to delete ends `UNDELETABLE` and is listed in the report. Cost if it never works: every kept reply is listed, none deleted. The live pilot checks it.

**Spec:** `docs/superpowers/specs/2026-10-10-hivewise-design.md`. The sections this plan argues from:
- "Security > Erasure", every sentence: who may erase; `kb forget <id>`; a merged id; retraction; `kb forget --person <id>`; keyed hashes; the table of surfaces.
- "Store adapter interface" ("`forget(id)` and `forget_person(person_id)` erase and return an erasure report"), "Withdrawal", "Status lifecycle" (the removals that write no tombstone), "Identity and scopes", "Topic owners" (rerouting), "Architecture > Notifier", "Error handling", "Evaluation and testing" (zero scope leaks; "The scope-leak suite covers erasure reports"), and "Milestones > M5".

The plan builds on M1 to M4c-2, all merged (main is 3df6c97). Every name below from them was read from that code. A deviation found during the build is a fix to this plan, made by the controller.

## The split

M5 is the git adapter, the plain-file fallback, export and import, the Helm chart, erasure reports, the docs and the public repo. That is more than 16 honest tasks, so it is split in three, as M4 was.

| Part | Builds | Ends with |
| --- | --- | --- |
| **M5a Erasure** (this plan, 12 tasks) | `forget_person`, erasure reports with the scope rule, deletion or listing of kept Slack replies and notifier messages, the erasure test suite, the security carries that touch erasure and Slack text | The erasure suite and the scope-leak suite green on memory, SQLite and Postgres |
| **M5b Git adapter and portability** | The git adapter, passing the store contract, the scope-leak contract and the erasure suite; `kb export` and `kb import`, lossless between every pair of adapters; the plain-file fallback export, its instructions file, and the zero-followed-injections gate over it | The three suites green on the git adapter; the round-trip matrix green |
| **M5c Release** | The Helm chart, the public docs, licence files in every package, the history secret scan, removal of private material, the measured exit table | The controller asks the user to make the repo public |

**Why this seam.** Erasure by person changes the `Store` protocol and its contracts. Doing it first means the git adapter is written once, against the final protocol, and joins three finished suites rather than chasing them. Export and import need the git layout, so they sit with the adapter. The chart, the docs and the release checks need everything else to exist. Each part leaves working, tested software: after M5a the two shipping stores erase completely; after M5b a KB moves between all three adapters; after M5c it deploys on Kubernetes and can be published.

**M5's exit lands in M5c**, whose last task measures all three clauses on the final tree and records them:

| Clause of the exit | Built in | Measured for the exit in |
| --- | --- | --- |
| "the contract suite is green on all three adapters" | M5b (the git adapter joins `StoreContract`, which M5a extends) | M5c |
| "export then import is lossless between every pair of adapters" | M5b | M5c |
| "the erasure test suite passes" | M5a on memory, SQLite and Postgres; M5b on git | M5c |

## Global Constraints

### Inherited

Everything in the M1 to M4c-2 plans' Global Constraints still binds, and so does every ruling in the deferral records under `docs/superpowers/followups/`, in the M4 standing rulings and in the M4c-1 and M4c-2 loop rulings. None is reopened here. That includes: secrets never in logs, exceptions, output, responses, audit rows or test assertions, with every leak check a bare boolean computed before any equality over the same text; synthetic fixtures; credentials only from the env var the config names; error messages naming types, status codes or fixed words only; the scope filter inside every retrieval query, with RLS second; approval always human, and `HIVEWISE_TEST=1` enabling nothing new; no network and no socket in any test, and no real `~` path; `NotAuthorised` answering exactly as `NotFound`; the one acting block per request, which no `await` interrupts; the U+0000 refusal on every route that takes caller text; server text printed through `one_line_safe`; a message row holding ids only; every mutating store call audit-logged; batches that do not nest, and a refusal audit that precedes a raise written outside any batch; no completion-role call, connector call or transport call inside a batch.

### Erasure

- **One batch, then the model.** Every write of one erasure lands in one `store.batch()`: the rows, the tombstones, the notices, the retired messages and, for a person, their record, keys, tokens and votes. Re-checks and rerouting run after it commits, outside any batch. A failure inside the batch leaves the store as it was, and a rerun does the whole erasure.
- **An erased person is refused by the store, not by each caller (ruling R10-1).** `forget_person`'s batch adds the id to a durable erased-persons set (`delete_person`, Task 4). Every `Store` write that would newly store an id in that set raises `ErasedPerson`, a `StoreError`, inside that write's own transaction, on every adapter. That covers author, approver, asker, expert, answerer, corroborator, recipient (but an `APP_REPLY` recall row's, Task 2), owner, delegate, a key's person, a token's owner or bound person, and a vote's person. `put_person` refuses an erased id too, unless it is passed `recreate=True`. Only `team.ensure_person` passes that, for `[solo]`, and it clears the id (ruling R10-2). An id the replaced record already holds passes only while that record still exists in the same transaction. A path that must degrade rather than raise checks `ingest_context.erased_person` inside its own write batch (Task 6). A harvest skips and counts, an ingest rejects `erased_person`, `post_notice` writes nothing, and a routed owner or expert is routed again in the batch. Everywhere else `ErasedPerson` reaches the route as 409 `{"error": "StoreError"}`, with no detail.
- **The report rule (spec Erasure > Who may erase).** A report, a route's answer and a command's output show claim text, sources and co-contributor names only for an item in a scope the runner reads. For every other item they show its id and counts, and nothing else: no scope, no claim, no source, no name. A candidate or expired row is someone's private review queue, so its text is shown only to the person erased, never to an admin erasing them.
- **A report is never stored.** Its text exists in the command's output only. What can be read again later is rebuilt from id-only records: the audit log and the outbox.
- **Secrets, tokens, keys, session values and link codes** never appear in an erasure report, an audit row, a log line or a test assertion. A report names a key or a token by count, never by id or hash.
- **The audit log keeps ids only.** No erasure writes claim text, a display name, a source link or a hash into an audit row. A person's id may be a `related_id` only when it is a stored person's, so no caller text reaches the log. The one exception is `mark_erased`, whose ids come from an operator's own export and pass its one-line check.
- **Authority is core's.** `forget_person` checks its runner itself (the person, or an admin), as `can_erase` does for an item. A route or command adds no rule of its own. Over HTTP a refusal answers exactly as an unknown id does.
- **Slack is reached only by the worker's transport.** No core function and no route calls Slack to delete a reply. They write a `RECALL` row; `recall_due` deletes it.
- **A new audit action, message kind or rule label breaks a pinned test.** Each task names the pinned file it must update.

### Decided where the spec is silent

Each is a decision, why, and its cost if wrong.

1. **`forget_person` also removes every item in the person's own `person:<id>` scope, whoever wrote it.** With the person gone, no one can read that scope, and what is in it is theirs. Cost: an item someone else wrote into that scope is erased, not orphaned; no one could read it either way.
2. **Erasure by name matches only unlinked authors.** An item whose author has no `person_id` and whose display name normalises to one of the person's confirmed speaker names is theirs (the spec's definition). An item whose author is linked to another person is never matched by name. Cost: none beyond the spec's own name-key over-block.
3. **The tombstone keys of a person's erasure** are `person:<id>`, the normalised display name recorded on the item (or merged entry), and each of the person's speaker names: the spec's list, and not the person's current display name when it differs from the recorded one. Cost: a re-harvest under a display name the person took after the item was written, and was never a speaker name, is not blocked. **Accepted cost, the Slack profile name:** a Slack-harvested item of a linked author is recorded under the person's display name (`pipeline.author_for`), and the store keeps no Slack profile name to stone. After the erasure, the same channel-day read again (a second or renamed source on the channel, whose cursor starts at `backfill_days`, or a reset cursor) yields the claims authored unlinked under the Slack profile name (ruling R2-1), which a stone covers only when it is one of the person's confirmed speaker names. Otherwise the erased person's claims, under their Slack profile name, come back as candidates in that source's review queue, read by the source's owner and delegate, and reach a scope only if one of them approves them again. The README tells an admin to confirm the person's Slack profile name as a speaker name before erasing them.
4. **A candidate or expired row the person authored is removed with no tombstone** (`discard_candidate`, `delete_item`), as the lifecycle's "nothing is kept" says; a held item they authored gets tombstones, as the spec says. Cost: a re-harvest of a never-approved claim comes back as a candidate for whoever reviews that source.
5. **Votes "cast by them, or by any token bound to or owned by them"** are those whose principal's `person_id` is theirs, or whose principal id is theirs, `agent:<their id>`, or `agent:<token id>` or `bot:<token id>` of a token `list_tokens` returns for them. Cost: a vote a bot they own cast on behalf of someone else goes too; the spec's sentence says so.
6. **Dispute-thread messages they were a member of are left to the notifier.** `enqueue_dispute_threads` already retires and reopens a current thread of an open dispute whose members changed (`_keep_thread`), and retires a SENT `opened` thread of a closed dispute with no SENT `closed` message (`_close_action`). Their own direct messages (a `NOTICE` or `REVIEW_QUEUE` row addressed to them, and a `DISPUTE_THREAD` row with `event == "ruled"`, which goes to one person alone) are retired in the erasure's batch. Cost: a group thread of an open dispute stays until the next worker tick, and a settled thread (its `closed` message SENT) that holds them stays SENT for good, listed in the report as `sent`.
7. **Team sources they own or are the delegate of are listed, not changed.** A source's owner is config. Cost: the source stays opted in under a person who no longer exists until an admin edits `[[sources]]`; `source_ready` already refuses a source whose owner changed.
8. **Erasing the last admin is allowed.** A person's right to be erased is not conditional, and `[server] admin_emails` grants admin at the next listed sign-in. Cost: a deployment with no admin until then.
9. **`kb forget --person` needs `--yes`.** It is irreversible and wide. Cost: one flag.
10. **A member who erases themself in remote mode also erases this machine's copies**: the local store's rows, the push queue's batches and the saved session. `kb.toml`, the device key file, the `needs-review/` records and the harvest cursors (`harvest-status.json` and the local store's connector cursors) stay, named in one line that says to delete the directory to remove them. Cost: a member who wanted to keep local copies must export first; the spec lists member-local copies as a surface to remove.
11. **The report's later read** (`GET /v1/items/{id}/erasure`, `kb erasure`) is for an admin or the person whose audit row erased that id; the read of the messages addressed to an erased person (`GET /v1/persons/{id}/erasure`) is for an admin alone, since that person can no longer sign in. A message is deleted by the worker after the command returns, so "deleted where supported, otherwise listed" cannot be answered at command time. Cost: two more routes.
12. **A kept Slack reply is deleted whole** when any item it cited is withdrawn, since the reply's text carried the claim: any kept reply that showed the item's claim, answered or not (an `unknown` or `unavailable` reply lists its citations under "Sources:", recorded as `slack_shown`). Cost: the other citations of that reply go with it.
13. **Kept replies are recalled on every withdrawal** (forget, retract, hold, decline), not only on a forget, as notifier messages are. Cost: a held item's replies are gone even if it is re-approved.
14. **`sealed-mac` masks a `.` and the 64 lowercase hex digits after it in every text deterministic redaction sees**, member sessions included, not only team sources. A session cookie, an enrol or CLI code and an on-behalf-of grant have the same shape. Cost: a `.`-prefixed 64-hex digest in prose is masked.
15. **No index is added for the person lookups.** Erasure by person is rare, and each lookup is one table scan. Cost: a slow erasure on a very large store.
16. **Needs-review chunks and connector cursors are not searched by person.** Neither records an author. The report names both as surfaces not searched. Cost: a redacted chunk quoting the person waits in a reviewer's bucket until dismissed.
17. **When someone else erases a person, that person's own machines keep their copies** (the local store's rows, the push queue, the saved session). Their session, keys and tokens are gone, so their harvester never syncs again, and `GET /v1/tombstones` serves only a person signed in in person; nothing Hivewise runs reaches those machines. The report names the surface `erased_persons_machines: kept_until_deleted_there`, and the README tells the person to delete that machine's install directory. Decision 10 covers a self-erasure run from the machine. Cost: an admin's erasure cannot reach a machine the person still holds.
18. **"Candidates from those tokens" are found by `author.person_id` alone.** A bot's `kb_add` candidate is authored by the token's owner when it was queued (`handlers._author`), and no record links a candidate to its token (`put_candidate` takes no actor). Cost: a bot's candidate queued under a previous owner stays in that owner's queue when the new owner is erased.

### Decided carries

Every line marked for M5 in the deferral records, each planned in a part of M5 or deferred past it ("post-1.0") with a reason. A ruling is settled; deciding its carry does not reopen it. The M3b record's "M5" is a final-review finding number (push-queue `rejected/`, done in c40eaf5), not a carry.

**Planned in M5a:**
- Deleting or listing the app's kept Slack replies when a cited item is withdrawn or forgotten (M4c-2, ruling R2-2): Tasks 2, 3 and 7.
- Masking a link-code mark in team-source text before any model sees it (M4c-2): Task 1.
- A delete that keeps failing; the report must list `RECALL` rows as pending (M4b): Task 7. No retry cap is added: a cap would mark a deletable message undeletable during an outage.
- The F5 local fallback's output line and its untested branch (M3b-2): Task 9.
- The meetings and Slack source material an erased item came from (M4c-1 Task 6 M-4, "with erasure reports and `kb forget --person`"): the report lists those source links as not owned by Hivewise (Task 7). The cursor's file names and the unsalted link hash are deferred, below.

**Planned in M5b:**
- `insert` and `put_candidate` refusing managed collections, "an M5 import path change" (M1): import needs a store call that writes links, merged entries and corroborations as exported.
- Pre-team local items in remote mode, "with kb export and kb import" (M3b-2, I5).
- `Scope.parse` accepting `team:platform\n` (M4c-2 Task 2 Minor): an import reads scopes from a file, so it must refuse one.
- The `email` redaction rule's quadratic time on a long run of its local-part characters with no `@` (found in M5a's plan review, not changed by Task 1): `redact_text(("." + "a" * 63) * 1600)` takes about 7.4 s on 3df6c97, nearly all of it the `email` pattern (0.47 s at a quarter of the length). The one small linear rewrite, a look-behind so a match starts only where a run starts, measured at 0.001 s on that input, also stops masking an address glued to the end of another (`a@b.com-x@y.com` keeps `x@y.com`), so it is not a pure speed change and is not made in M5a. The M5b planner fixes the rule with its own timing test and a test that every existing email case masks as before, glued addresses included.

**Planned in M5c:**
- `set_role`'s BYPASSRLS check order (M3b-2): a small Postgres hardening before the public release.
- Postgres before 16 (M3b-2): the docs and the chart state the floor (16; tested on 17), and the store refuses an older server.
- Member packages without a LICENSE file (M1 Task 1 Minor), and the CI workflow without a `permissions` block (M1): public-repo hygiene.
- Later joiners of a mapped channel (T8-1), the Slack jobs on the event loop, duplicate events with two server processes, and unsigned `/slack/*` requests writing audit rows: none is fixed, each shapes the public docs and the chart (one server replica, one worker, probes that tolerate a blocked loop, an ingress rate limit).

**Deferred past M5 (post-1.0), each with its reason:**
- **Later joiners of a mapped private channel read its old thread answers (T8-1).** Accepted by ruling; the operator rule is in the README and runbook and goes into the public docs (M5c). Slack's `member_joined_channel` event could close it, at the cost of a new event subscription and a search of the audit log by channel.
- **The Slack app's background jobs run on the event loop** (M4c-2 Task 7). A fix needs a store connection per worker thread; `/v1/answer` has the same shape since M3b. The chart's probes and docs account for it (M5c).
- **A thread post that timed out may leave a copy no row records**, and **an audit write that fails after a reply was posted** (M4c-2 Tasks 7 and 8). No id exists to delete by. Closing it needs the app to search its own thread.
- **A `closed` message still PENDING when the members change**, and **a dispute whose `opened` thread FAILED** (G-4, T4-2). The ruling stays in `kb disputes`.
- **Duplicate events dropped by an in-memory id set; every unsigned `/slack/*` request audited; the first `/slack/commands` making `auth.test`.** One server process is the supported shape (M5c); the proxy rate-limits `/slack/*`. `first_delivery` being insertion-ordered, not a true LRU (M4c-2 Task 5), is harmless with the 2,048-id window, as the record says.
- **What remains of C-1**: a `taken` code (R2-3, settled), a code broken by whitespace, a code the app never sees, and a Slack-id claim of 80 non-ASCII characters. Accepted costs; the runbook tells members never to paste a code.
- **Tombstone times from the writer's clock** (M3b-2). A fix needs a sequence-based sync cursor; the NTP assumption is documented.
- **`orphaned_held` truncating at `SEARCH_MAX`; `grant_app_role` on every open; `git_email` uniqueness** (M3b-2). No one has 1,000 held items; a read-only DSN is a feature; nothing in 1.0 reads `git_email` (M5b's git adapter commits under one fixed identity).
- **An expired flagged question whose reviewer left** (M4a). Never served; an admin can `kb forget` it.
- **An approved team candidate whose approver lost review rights** (M4b). Fails closed.
- **The M4b page minors**: an expired session on a POST; a removed source whose owner left; a replaced owner who is the delegate; `kb review web --port 80`. UX.
- **The meetings cursor's file names and the unsalted meeting-link hash** (M4c-1). The cursor is server-only and the file is the source owner's; the link change has no lock-in, so it can follow 1.0.
- **Slack clients not closed after a failed build; `count_message_errors` scanning; a `NOT_SPEAKERS` continuation line; a Slack day skipped whole; a directory symlink at the depth limit; a stale `notify_email`, bearer sign-ins churning, `header_address` without a unit test; SQLite `json_each`; a render-raising message at `max_attempts`; encoded words in a Subject; persons read twice per send; the live-screen tool** (M4c-1). Each harmless or operator-visible, as its line says; the second persons read is one extra store read per send.
- **The parked Minors of M4c-2's task reviews**, each group with its reason: Task 2's `_SLASH_COMMAND` pin and `action_body`'s fixed fields, Task 3's redundant block id, unpacked actions and the `<https://evil.test|the wiki>` fragment `test_button_text_is_plain_text` could add, Task 4's untested whole `ruled` chain, Task 12's near-vacuous token check, unscanned `recorded.bodies` and mypy note, and Task 13's comment match are test polish (each guarded behaviour is pinned by another test, and none touches privacy); Task 4's re-read in one batch is a redundant read with no behaviour change; Task 6's `<title>` and Task 8's mention alias are cosmetic, and Task 8's second `identity()` call per mention is one extra call that `SlackClient` answers from its cache; Task 11's `since` echo is brief-specified and its exact-dict leak check is test polish. The `rstrip("/")` helper and `signed in:` beside the insecure line are refactor and UX polish with no behaviour or privacy effect. The two leak-suite cases (shared mid-answer, the direct-message fallback) tighten coverage of paths already pinned: the thread path by the 14 tests of `test_server_leaks_slack.py`, each failing under M4c-2's eight overlay mutations, and the fallback by `test_slack_answers.py`.

### Environment, tests and commits

- **Postgres in tests:** every Postgres test calls `hivewise_postgres.testing.require_dsn()`, which skips cleanly without `HIVEWISE_PG_DSN`. CI runs `pgvector/pgvector:0.8.7-pg17`.
- **No network and no socket in any test.** Slack is `FakeSlack` behind `httpx.MockTransport`; OIDC is `FakeIssuer`; transports are `FakeTransport`; models are the fake, offline or scripted completers.
- **Strict mypy refuses implicit re-exports.** Import each name from the module that defines it. The Interfaces blocks name that module.
- **A test that needs an env var unset** deletes it with `monkeypatch.delenv(NAME, raising=False)`; one that needs it set uses a synthetic `setenv`.
- **Test helpers that take a secret or code** start with `__tracebackhide__ = True`.
- **Every test must be able to fail.** Each task has a bite-check step: the implementer copies the named module into the session scratchpad, applies the named mutation there, runs the named test against the copy (the scratchpad first on `PYTHONPATH`), sees it fail, and confirms `git status --short` is empty. The worktree is never edited for a bite check.
- **Run steps:** every run step begins with `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m5-venv` and runs each tool through `uv run --project .`. `pyproject.toml`'s `addopts` already holds `-q`, so no run step adds one. The baseline is the count the controller records on 3df6c97; M4c-2's record measured 3378 passed, 4 skipped with Postgres. "Run → FAIL" means `uv run --project . pytest -p no:cacheprovider <the task's test files>`. The **PASS gate** of every task is the full gate, with `HIVEWISE_PG_DSN` set:

  ```
  export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m5-venv && uv run --project . pytest -p no:cacheprovider && uv run --project . mypy && uv run --project . ruff check . && uv run --project . ruff format --check . && uv lock --check
  ```

- **Any command that prints environment or rendered config** starts with `env -u HIVEWISE_MODEL_API_KEY -u HIVEWISE_EMBED_API_KEY -u HIVEWISE_SLACK_BOT_TOKEN -u HIVEWISE_SMTP_PASSWORD -u HIVEWISE_SLACK_SIGNING_SECRET -u HIVEWISE_SESSION_SECRET -u ANTHROPIC_API_KEY`. M5a adds no secret variable.
- **Test module basenames stay unique** across the workspace: no `tests/__init__.py`. The new modules are `core/tests/test_kept_replies.py`, `test_erasure_person.py`, `test_erasure_report.py` and `test_erasure_suite.py`; `adapters/sqlite/tests/test_erasure_sqlite.py`; `adapters/postgres/tests/test_pg_erasure.py`; `server/tests/test_server_erasure.py`; `harvester/tests/test_erasure_cli.py`.
- **Shared test helpers:** `hivewise_core.testing.factories`, `.questions`, `.sources`, `.transport`, `.slack`, `.scope_leaks` and the new `.erasure`; `hivewise_server.testing`. No test module defines its own copy of one.
- **Test persons.** `TEAM_PERSONS`: p1 Alice and p3 Carol in `team:platform`, p2 Bob in `team:finance`, all three in `org:acme`; p4 Dave in nothing; p0 Root, the admin, in nothing. `speaker_persons()` gives p3 the speaker name `Carol C.`. `seed_team` writes a platform item Dave wrote and Alice approved: an author who cannot read his own item's scope.
- **Parallel lanes.** Tasks that share a file must not run in parallel. A full gate runs on the merged tree after every parallel merge.
  - **Tasks 1 and 4 may run side by side, and Task 2 after Task 4, beside Task 1** (Task 2 reads Task 4's `query_audit(related_id=...)`). Task 1 owns `core/hivewise_core/privacy/redact.py`, `evals/hivewise_evals/privacy/planted.jsonl`, `core/tests/test_privacy_redact.py` and `core/tests/test_team_pipeline.py`. Task 2 owns `core/hivewise_core/records.py`, `ingest_context.py`, `withdrawal.py`, `server/hivewise_server/slack/answering.py`, `server/hivewise_server/pilot.py`, `core/tests/test_records.py`, `core/tests/test_kept_replies.py`, `server/tests/test_slack_mentions.py`, `server/tests/test_slack_answers.py` and `server/tests/test_server_leaks_slack.py`, and, after Task 4, edits `persons_named`'s `APP_REPLY` clause in `core/hivewise_core/store.py`. Task 4 owns `core/hivewise_core/store.py`, `core/hivewise_core/errors.py`, `memory_store.py`, both adapters' `store.py`, the new migrations `adapters/sqlite/hivewise_sqlite/migrations/0006_erased_persons.sql` and `adapters/postgres/hivewise_postgres/migrations/0004_erased_persons.sql`, `core/hivewise_core/testing/contract.py`, `harvester/hivewise_harvester/team.py`, and the pinned `adapters/sqlite/tests/test_connection.py` and `adapters/postgres/tests/test_pg_connection.py`; it adds one test to `harvester/tests/test_cli.py`, whose forget assertions Task 9 edits later, never beside it.
  - **Task 3 after Task 2:** it owns `server/hivewise_server/worker.py` and `server/tests/test_worker.py`.
  - **Tasks 5, 6 and 7 in that order, one at a time, after Tasks 2 and 4:** each edits `core/hivewise_core/erasure.py`. Task 5 also owns `core/hivewise_core/scopes.py` and `core/tests/test_scopes.py`; Tasks 5 and 6 share `core/tests/test_erasure_person.py` and `core/hivewise_core/testing/erasure.py`, which Task 5 creates; Task 6 also owns `core/hivewise_core/ingest.py`, `sources.py`, `feedback.py`, `serving.py`, `disputes.py` and `questions.py`, which no other M5a task edits, and adds `erased_person` and `post_notice`'s erased-recipient check to `core/hivewise_core/ingest_context.py`, which Task 2 (done before Task 5 starts) owns and no task beside Task 6 edits; Task 7 owns `core/hivewise_core/wire.py` and `core/tests/test_erasure_report.py`. Task 6's tests live in `test_erasure_person.py` only: it edits none of `test_ingest.py`, `test_team_harvest.py`, `test_feedback.py`, `test_serving.py`, or Task 1's `test_team_pipeline.py`, so Tasks 1 and 3, which may still be running beside it, share no file with it.
  - **Task 8, then Task 9, after Task 7:** Task 8 owns `server/hivewise_server/routes/__init__.py`, `routes/items.py`, `routes/persons.py`, `server/tests/test_server_erasure.py` and the pinned `server/tests/test_server_items.py` and `server/tests/test_server_tombstones.py`. Task 8 also edits the remote forget decode in `harvester/hivewise_harvester/cli/__init__.py`, which Task 9 edits after it. Task 9 owns `harvester/hivewise_harvester/cli/__init__.py`, `cli/team_cmd.py`, `cli/_common.py` (with `_ensure_solo_person`), `harvester/hivewise_harvester/push.py`, `harvester/tests/test_erasure_cli.py` and the forget assertions of `harvester/tests/test_cli.py` (the three pinned tests Task 9's Files name), and adds tests to `server/tests/test_server_erasure.py` and `server/tests/test_server_items.py`, which is why it follows Task 8.
  - **Task 10 may run beside Tasks 8 and 9** (after Tasks 3 and 7): it modifies `core/hivewise_core/testing/erasure.py` (adding `ErasureContract`) and owns the three suite modules and the root `conftest.py`.
  - **Task 11 after Task 8**, beside Tasks 9 and 10: it owns `core/hivewise_core/testing/scope_leaks.py` and `server/tests/test_server_leaks.py`.
  - **Task 12 last and alone:** it owns `README.md`, `CONTRIBUTING.md` and `docs/`.
  - `uv.lock` and `pyproject.toml` are edited by no task.
- **Commits:** commit after every task, one `git` command per Bash call, with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never push.

## Review Focus

1. **A person erased while their things are still in flight.** After `forget_person`, their device's next push, their agent token's next call, their session cookie and their pressed Slack button must each be refused as an unknown key, a revoked token, no session and an unlinked user, and none may bring a row back. So must a write that read them before the erasure and commits after it, including one whose author is unlinked and named only by their speaker name. The paths are a harvest, an ingest past step 1, a screened vote, a screened `kb_add`, a flagged `kb_ask`, a ruling, a question or dispute routed to them, a notice to them, a key enrolled, a token issued or handed to them, and a Slack reply posted across the withdrawal of an item it cited (still recalled). Each either writes nothing of theirs or is routed past them, and the store refuses any write that names them (`ErasedPerson`). Pinned in Task 4 (`test_a_write_naming_an_erased_person_is_refused`) and Task 6 (`test_a_harvest_that_read_them_before_the_erasure_queues_nothing_of_theirs`, `test_an_ingest_that_passed_step_1_before_the_erasure_writes_nothing_of_theirs`, `test_a_vote_screened_before_the_erasure_is_not_recorded`, `test_a_kb_add_screened_before_the_erasure_queues_nothing`, `test_a_question_or_dispute_routed_before_the_erasure_names_someone_else`, `test_a_contest_after_the_erasure_notifies_no_one_erased`, `test_a_kb_ask_screened_before_the_erasure_queues_nothing`, `test_a_ruling_checked_before_the_erasure_is_not_written`). The Slack reply is pinned in Task 2 (`test_a_thread_reply_posted_across_a_forget_is_recalled`, `test_a_reply_recorded_after_the_withdrawal_is_recalled`). Also pinned in Task 8 (`test_an_erased_persons_credentials_all_stop`, `test_a_key_or_token_made_across_the_erasure_is_not_stored`) and Task 10 (`test_a_push_from_an_erased_persons_key_is_rejected`).
2. **A namesake.** Carol holds the speaker name `Carol C.`; another unlinked speaker's items carry `Carol C.`; a linked person's display name is also `Carol C.`. Erasing Carol must remove the unlinked speaker's items (the spec's rule) and never the linked person's. Pinned in Task 5 (`test_a_name_matches_only_unlinked_authors`).
3. **An erasure that fails half way, and one run twice.** An exception inside the batch must leave every row, record and message as it was; the rerun must complete; a second run after success must answer as an unknown person. Pinned in Task 6 (`test_a_failure_inside_the_batch_leaves_everything`, `test_a_second_run_finds_no_one`) and Task 10 on every adapter.
4. **A runner who cannot read what they erase.** Dave erasing himself, whose one item sits in a team he is not in, and Root, an admin in no team, erasing Alice: each report must hold ids and counts for those items and no scope, claim, source link or name, in the model, in the HTTP body and in every printed line. Pinned in Task 7 (`test_an_unreadable_item_is_an_id_and_counts`), Task 9 (`test_the_printed_report_holds_no_unreadable_text`) and Task 11.
5. **Hostile text in a report.** A claim holding a newline, an ANSI escape, a bidi override, `<!channel>` or a line shaped like one of the report's own lines must print as one safe line that cannot be read as another line of the report. Pinned in Task 7 (`test_report_text_is_one_safe_line`) and Task 9 (`test_a_hostile_claim_cannot_forge_a_report_line`).

---

## File Structure

```
core/hivewise_core/privacy/redact.py              RULES gains sealed-mac
evals/hivewise_evals/privacy/planted.jsonl        one planted row for sealed-mac
core/hivewise_core/records.py                     MessageKind.APP_REPLY and its validation; OutboxMessage.named_scopes
core/hivewise_core/ingest_context.py              SLACK_ANSWER, SLACK_DISPUTED, SLACK_FLAGGED, SLACK_SHOWN, KEPT_REPLY_ACTIONS, recall_kept_replies, recall_withdrawn_citations, named_scopes (Task 2); erased_person, post_notice's erased-recipient check (Task 6)
core/hivewise_core/ingest.py                      Task 6: _in_flight_problem (erased person, candidate_gone) in every write batch of _ingest_one and _ingest_question; _ingest_question routes past an erased expert in its write batch
core/hivewise_core/disputes.py                    Task 6: open_or_join routes a new dispute past an erased owner in its batch
core/hivewise_core/sources.py                     Task 6: _put_candidates skips an erased author, or an unlinked one an erased person's speaker name names, counted in SourceRun.ignored
core/hivewise_core/feedback.py                    Task 6: kb_feedback's batch refuses an erased person or a revoked token
core/hivewise_core/serving.py                     Task 6: kb_add puts its candidate in one batch that re-checks the author and the tombstones
core/hivewise_core/questions.py                   Task 6: kb_ask routes a flagged question past an erased reviewer in its batch
core/hivewise_core/withdrawal.py                  _withdraw_writes recalls kept replies
server/hivewise_server/slack/answering.py         imports the audit actions from core; record_answer writes slack_shown rows for a kept unknown or unavailable reply, and recalls a reply whose citation was withdrawn mid-answer (Task 2)
server/hivewise_server/pilot.py                   imports SLACK_ANSWER from core
server/hivewise_server/worker.py                  build_recall_transport, UnconfiguredSlack; tick and run_loop take recall
core/hivewise_core/errors.py                      ErasedPerson(StoreError)
core/hivewise_core/store.py                       Store gains the person lookups and deletes, is_erased, erased_person_ids and mark_erased, put_person's recreate, and query_audit's related_id; authored_by, persons_named, refuse_erased (Task 4); persons_named names no one for an APP_REPLY (Task 2)
core/hivewise_core/memory_store.py                the eleven methods (Task 4's eight lookups and deletes, `is_erased`, `erased_person_ids`, `mark_erased`); put_person's recreate; the erased set and its guard on every person-naming write; query_audit's related_id
adapters/sqlite/hivewise_sqlite/store.py          the eleven methods (Task 4's eight lookups and deletes, `is_erased`, `erased_person_ids`, `mark_erased`); put_person's recreate; the erased set and its guard on every person-naming write; query_audit's related_id
adapters/postgres/hivewise_postgres/store.py      the eleven methods (Task 4's eight lookups and deletes, `is_erased`, `erased_person_ids`, `mark_erased`); put_person's recreate; the erased set and its guard on every person-naming write; query_audit's related_id
harvester/hivewise_harvester/team.py              Task 4: ensure_person passes put_person's recreate=True
adapters/sqlite/hivewise_sqlite/migrations/0006_erased_persons.sql      NEW: the erased_persons table
adapters/postgres/hivewise_postgres/migrations/0004_erased_persons.sql  NEW: the erased_persons table and its write policy
core/hivewise_core/testing/contract.py            the "person erasure" section
core/hivewise_core/scopes.py                      ScopeGraph.without
core/hivewise_core/erasure.py                     NEW: PersonErasure, forget_person, the report builders, erasure_status
core/hivewise_core/wire.py                        ErasedItemView, MessageLine, PersonRecordsView, ErasureReportView, ERASURE_SURFACES
server/hivewise_server/routes/__init__.py         run_path_read_handler
server/hivewise_server/routes/items.py            forget answers the report; GET /v1/items/{item_id}/erasure
server/hivewise_server/routes/persons.py          POST /v1/persons/{person_id}/forget; GET /v1/persons/{person_id}/erasure
harvester/hivewise_harvester/cli/__init__.py      Task 8: remote forget decodes the report; Task 9: kb forget --person, --yes, --json; kb erasure
harvester/hivewise_harvester/cli/team_cmd.py      _report_lines
harvester/hivewise_harvester/cli/_common.py       the local fallback's line; _ensure_solo_person
core/hivewise_core/testing/erasure.py             NEW (Task 5): the shared erasure test helpers; Task 6 adds snapshot, ErasingCompleter and Contradicting; Task 10 adds ErasureContract
harvester/hivewise_harvester/push.py              refused_ids
core/tests/test_erasure_suite.py, adapters/sqlite/tests/test_erasure_sqlite.py, adapters/postgres/tests/test_pg_erasure.py   NEW
conftest.py                                       register_assert_rewrite for the erasure contract
core/hivewise_core/testing/scope_leaks.py         the erasure-report cases
docs/superpowers/followups/2026-11-21-m5a-deferred.md   NEW: measurements, rulings, carries
README.md, CONTRIBUTING.md, docs/pilot/m4-pilot-runbook.md, docs/superpowers/followups/*.md (marks)
```

---

### Task 1: A sealed value's MAC is masked before any model sees it

M4c-2's carry. A link code is a sealed value (`session.seal`): unpadded base64url, a `.`, then 64 lowercase hex digits. `redact._NOT_SECRET` spares a bare 64-hex run, so the MAC half of a code typed in a harvested channel reaches the extraction model today. A session cookie, an enrol code, a CLI code and an on-behalf-of grant have the same shape, so the rule runs on every text (decision 14).

**Files:**
- Modify: `core/hivewise_core/privacy/redact.py` (`RULES`), `evals/hivewise_evals/privacy/planted.jsonl`
- Test: `core/tests/test_privacy_redact.py` (pinned: `test_rules_are_ordered_and_labelled`), `core/tests/test_team_pipeline.py`

**Interfaces:**
- Consumes (as built): `redact.Rule(label, pattern, keep_prefix)`; `redact.RULES: tuple[Rule, ...]`; `redact_text(text, *, blocklist=(), names=()) -> Redaction` (`.text`, `.counts`); the planted rows, one JSON object per line with `text`, `secrets` and `label`; in `test_team_pipeline.py`: `run(doc, *, roles=None, **kw)`, `Recorders` (`.roles()`, `.prompts()`), and `meeting`, `leaks` from `hivewise_core.testing.sources`.
- Produces: `Rule("sealed-mac", re.compile(r"\.[0-9a-f]{64}"), False)`, placed in `RULES` right after `jwt`. It masks the `.` and the 64 digits as `[REDACTED:sealed-mac]`; hex after the 64th digit is left. No look-around, so it is linear.

- [ ] **Step 1: Write the failing tests**

```python
# core/tests/test_privacy_redact.py: add `import time` to the imports (RULES is already imported)
MAC = "0123456789abcdef" * 4                      # synthetic
SEALED = "eyJwIjoicDEifQ." + MAC                  # a payload, a dot, the MAC

def test_a_sealed_values_mac_is_masked() -> None:
    out = redact_text(f"my link code is {SEALED} thanks")
    leaked = MAC in out.text
    assert not leaked
    assert out.counts["sealed-mac"] == 1
    assert redact_text(out.text).text == out.text          # idempotent

def test_a_sealed_value_glued_to_more_hex_is_still_masked() -> None:
    out = redact_text(f"x.{MAC}abc")
    leaked = MAC in out.text
    assert not leaked

def test_a_named_digest_is_still_readable() -> None:
    text = f"commit: {MAC}"
    assert redact_text(text).text == text                   # no dot before it

def test_sealed_mac_is_linear_on_hostile_input() -> None:
    # The rule's own pattern alone, never redact_text: the email rule is quadratic on this input (carried to M5b).
    rule = next(r for r in RULES if r.label == "sealed-mac")
    text = ("." + "a" * 63) * 1600                          # ~100k characters, no match
    started = time.monotonic()
    assert rule.pattern.search(text) is None
    assert time.monotonic() - started < 1.0

# test_rules_are_ordered_and_labelled: add "sealed-mac" after "jwt" in the pinned list.

# core/tests/test_team_pipeline.py
def test_a_link_code_in_a_transcript_reaches_no_model() -> None:
    recorders = Recorders()
    run(meeting(("Carol C.", f"paste this: {SEALED}")), roles=recorders.roles())
    leaked = any(leaks(MAC, prompt) for prompt in recorders.prompts())
    assert not leaked
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL: `KeyError: 'sealed-mac'`, `StopIteration` in `test_sealed_mac_is_linear_on_hostile_input`, and the pinned label list differs.

- [ ] **Step 3: Implement**

Add the rule. Add one line to `planted.jsonl`: `{"text": "She pasted the link code eyJwIjoiZmFrZSJ9.<MAC> into the channel.", "secrets": ["<MAC>"], "label": "sealed-mac"}`, with `<MAC>` the 64 digits above written out. `evals/tests/test_privacy_evals.py` then passes unchanged: it requires one planted row per rule label.

- [ ] **Step 4: Bite check**

In the scratchpad copy of `redact.py`, delete the rule: the two masking tests, the timing test (`StopIteration`) and the team test fail.

- [ ] **Step 5: Run the PASS gate**, then `env -u HIVEWISE_MODEL_API_KEY -u HIVEWISE_EMBED_API_KEY -u HIVEWISE_SLACK_BOT_TOKEN -u HIVEWISE_SMTP_PASSWORD -u HIVEWISE_SLACK_SIGNING_SECRET -u HIVEWISE_SESSION_SECRET -u ANTHROPIC_API_KEY uv run --project . python -m hivewise_evals --threshold 1.0`

Expected: PASS; the privacy line still reads `"redaction_recall": 1.0, "misses": []`.

- [ ] **Step 6: Commit**

```bash
git add core evals
git commit -m "feat(privacy): mask a sealed value's MAC before any model sees it"
```

### Task 2: A Slack reply the app kept is recalled when an item it cited is withdrawn

Ruling R2-2's carry. Each kept answered or disputed reply already has ids-only audit rows (`slack_answer`, `slack_disputed`, `slack_flagged`), one per shown citation, with `related_id` `<channel>:<ts>`. A reply whose answer is `unknown` or `unavailable` still lists its citations' claims under "Sources:" (`serving.kb_answer` returns the retrieved citations with both, `replies.answer_message` prints them) and has none today, since `record_answer` returns for any status outside `_RECORDED`; it gains `slack_shown` rows. A withdrawal now turns each into a `RECALL` outbox row that `recall_due` deletes through the Slack transport.

**Files:**
- Modify: `core/hivewise_core/records.py`, `core/hivewise_core/ingest_context.py`, `core/hivewise_core/withdrawal.py` (`_withdraw_writes`), `core/hivewise_core/store.py` (`persons_named`'s `APP_REPLY` clause), `server/hivewise_server/slack/answering.py`, `server/hivewise_server/pilot.py`
- Test: `core/tests/test_kept_replies.py` (new), `core/tests/test_records.py` (two new tests, and the pinned `test_an_outbox_message_holds_ids_and_times_only`, whose field set gains `"named_scopes"`), `server/tests/test_slack_mentions.py` (two new tests), `server/tests/test_slack_answers.py` (two new tests), `server/tests/test_server_leaks_slack.py` (`SLACK_ACTIONS` gains `SLACK_SHOWN`, imported from `hivewise_core.ingest_context`)

**Interfaces:**
- Consumes (as built): `OutboxMessage.build(**fields)`; `OutboxMessage._names_what_it_is_about`; `MessageState.RECALL`; `Store.query_audit(*, item_id=None, since=None, related_id=None) -> list[AuditEvent]` (`related_id` from Task 4); `Store.list_messages(*, states=None, kind=None, names_item=None, ...)` (`names_item` matches `item_id` or any id in `included`); `Store.put_message(message, *, actor)`; `ingest_context.recall_for_item(store, item_id, *, now, actor) -> int`; `ingest_context.audit(store, *, action, item_id, actor, now, related_id=None)`; `withdrawal._withdraw_writes(store, item_id, *, context, actor, remove)`; `withdrawal.retract`, `forget_item`, `compromise_key`, `decline`; `notifier.recall_due(store, transport, *, now, actor) -> list[str]`; `schema.new_item_id() -> str`; `hivewise_core.testing.transport.FakeTransport` (`.deleted`, `.undeletable`, `.delete_failures`); `hivewise_core.testing.questions.question_context(clock, *, graph=None, owners=None)`; `hivewise_core.testing.sources.graph_of(store)`, `opted_in(store, config=None)`; `Store.get_dispute(dispute_id) -> Dispute | None` (`Dispute.scope`), `Store.open_dispute(dispute, *, actor)`, `Store.get_source_state(name) -> SourceState | None` (`SourceState.scope`); `OutboxMessage.dispute_id`, `.source`, `.event`; `hivewise_core.testing.factories.make_dispute(item_ids=None, **overrides)`; `ingest_context.INGEST_READER`; `schema.Status` (`RETRACTED`, `HELD`); `serving.Citation` (`.id`, `.scope`); `answering.record_answer(ctx, answer, *, person_id, sent)` and `SHOWN_CITATIONS`; `withdrawal.forget_item(store, item_id, *, person_id, everyone, context, actor)`; `ServerContext.ingest_context()`; `replies.post_private` (ephemeral outside a `D` channel, else a direct message; `Sent(post=None)` for an ephemeral one); in `server/tests/test_slack_answers.py`, `asked(client, clock, text, user, channel="C0PLATFORM")`, `rows(store, action="slack_answer")`, `_Down` and `hivewise_server.testing`'s `with_slack`, `link_team`, `slack_facts`; in `server/tests/test_slack_mentions.py`, `_ready`, `mentioned`, `rows` and the `handlers.answer` monkeypatch of `test_a_member_who_joins_while_the_answer_is_written_makes_it_private`.
- Produces:
  - `records.MessageKind.APP_REPLY = "app_reply"`. `_names_what_it_is_about` accepts one only when it has an `item_id`, a `transport_ref`, exactly one recipient, and a state of `RECALL`, `DELETED` or `UNDELETABLE`.
  - In `hivewise_core.ingest_context`: `SLACK_ANSWER = "slack_answer"`, `SLACK_DISPUTED = "slack_disputed"`, `SLACK_FLAGGED = "slack_flagged"`, `SLACK_SHOWN = "slack_shown"` (a kept reply whose answer is `unknown` or `unavailable`, which still showed its citations), `KEPT_REPLY_ACTIONS: frozenset[str]` of the four, `KEPT_REPLY_TRANSPORT = "slack"`. `answering.py` and `pilot.py` import them from here and define none; `pilot.py` still counts `SLACK_ANSWER` only.
  - `answering.record_answer(ctx, answer, *, person_id, sent)`: for an answer whose status is in `_RECORDED`, as built. For any other status, when `sent.post` is not None, one `SLACK_SHOWN` row per shown citation (`answer.citations[:SHOWN_CITATIONS]`, flagged or not): the citation's id, the asker as actor, `sent.post` as `related_id`; nothing for an ephemeral reply (`sent.post is None`). Either way it then calls `recall_withdrawn_citations` (below). `answer_mention`'s `answer.status not in _RECORDED` branch keeps `_private`'s `Sent` and calls `record_answer` with it when it is not None; `answer_privately` already calls it for every status.
  - `ingest_context.recall_kept_replies(store: Store, item_id: str, *, now: datetime, actor: str) -> int`: for each distinct `related_id` among the item's audit rows whose action is in `KEPT_REPLY_ACTIONS`, in audit order, skipping a row whose `related_id` is None (an ephemeral reply, `Sent(post=None)`, which Slack keeps for no one; ruling R2-2), unless an `APP_REPLY` message naming the item already holds `transport_ref == f"{KEPT_REPLY_TRANSPORT}:{related_id}"`, it writes `OutboxMessage.build(id=new_item_id(), kind=MessageKind.APP_REPLY, recipients=[event.actor], item_id=item_id, included=<cited>, state=MessageState.RECALL, created_at=now, not_before=now, transport_ref=f"{KEPT_REPLY_TRANSPORT}:{related_id}")`, `<cited>` being the item id of every audit row of `store.query_audit(related_id=related_id)` whose action is in `KEPT_REPLY_ACTIONS`, each once, in audit order (every citation the reply showed, `item_id` among them, since `record_answer` writes one row per shown citation under one `related_id`). Because `names_item` matches `included`, the "already holds" check finds the row when a second cited item is withdrawn later, and writes no second row. `sent_at` stays None and `attempts` 0, so the notifier's rate limit never counts it. How many it wrote. It opens no batch.
  - `store.persons_named` of an `OutboxMessage` whose kind is `APP_REPLY` is `frozenset()`, so Task 4's guard never refuses one. Its recipient is the asker (`record_answer`'s audit actor), under a new message id with nothing stored, and that asker may be erased by then; a refusal would roll back the whole withdrawal batch of someone else's item. The row only recalls a post already made: the transport deletes it by `transport_ref` alone, and the asker's id is already kept in the `slack_answer` audit row by design ("Audit actor ids are kept by design").
  - `ingest_context.recall_withdrawn_citations(store: Store, cited: Mapping[str, str], *, now: datetime, actor: str) -> int`: `cited` maps each citation id a kept reply showed to the scope its citation showed. In one `store.batch()`, for each id in order whose row is gone (`store.get(id, INGEST_READER) is None`) or whose status is `Status.RETRACTED` or `Status.HELD`, it calls `recall_kept_replies(store, id, now=now, actor=actor, scope=<the row's scope when it has one, else cited[id]>)`; how many rows it wrote. It closes the race in which a forget, retract, hold or decline from another process (an operator's `kb forget`, `kb retract`, `kb forget --person` or `kb key revoke` on the team store) commits between `handlers.answer`'s read and `record_answer`'s audit rows, so the withdrawal's batch found no row to recall. `recall_kept_replies`' "already holds" check keeps a withdrawal that committed after the audit rows from writing a second row.
  - `answering.record_answer` calls `recall_withdrawn_citations(ctx.store, {c.id: c.scope for c in answer.citations[:SHOWN_CITATIONS]}, now=ctx.clock(), actor=person_id)` after its last audit row, when `sent.post` is not None, whatever the answer's status.
  - `_withdraw_writes` calls `recall_kept_replies` right after `recall_for_item`, in the same batch, and passes `scope=str(item.core.scope)` (the row it read before `remove()`) to both, as `_co_contributor_notices` and `_hold_writes` do.
  - **The readability record (rulings R3-1 and R4-1).** `OutboxMessage.named_scopes: list[str] | None = None`: the sorted, distinct scopes of every item the message names (its `item_id` and each id in `included`) and of the scoped record it is about (a `DISPUTE_THREAD` message's `dispute_id`, a `REVIEW_QUEUE` message's `source`), written when a withdrawal retires it, while those scopes are still known; None means not recorded. It is a field of the record, so it travels in `record_json` (SQLite `0004_sources_outbox.sql`, Postgres `0002_sources_outbox.sql`) and needs no migration of its own (Task 4's erased-persons tables are M5a's only migrations), and a stored row without the key validates to None. It is written by the existing `Store.put_message` upsert; `replace` carries it through every later state change (`_settle_recall`).
  - `ingest_context.named_scopes(store: Store, message: OutboxMessage, *, known: Mapping[str, str]) -> list[str] | None`: for each named id, `known[id]`, else the scope of its row (`store.get(id, INGEST_READER)`), else the target's scope of its merged entry (`store.merged_entry`); then, by kind, the record it is about: `DISPUTE_THREAD` (`opened`, `closed` and `ruled` alike), `store.get_dispute(message.dispute_id).scope`; `REVIEW_QUEUE`, `store.get_source_state(message.source).scope`. `NOTICE` and `APP_REPLY` are about the item their `item_id` names, and a `NOTICE` built from a `CO_CONTRIBUTOR` notice names none (its `item_id` is None, and the `Notice` record holds no scope). None as soon as one id or record resolves to none, so an unknown scope fails closed. A message naming no item and no scoped record records `[]`, which shows its `ref` to no one (ruling R4-1).
  - `retire_message(store, message, *, now, actor, known: Mapping[str, str] | None = None)` writes `named_scopes=named_scopes(store, message, known=known or {})` on the row it writes. `recall_for_item(store, item_id, *, now, actor, scope: str | None = None)` passes `known={item_id: scope}` when given. `recall_kept_replies(..., scope: str | None = None)` writes the same field on each `APP_REPLY` row, over its `item_id` and its `included`, from `known={item_id: scope}`: a cited id with no row and no merged entry makes it None. The notifier's and `sources.py`'s calls stay as they are.

- [ ] **Step 1: Write the failing tests**

```python
# core/tests/test_kept_replies.py — fixtures: clock (FakeClock), store (MemoryStore over TEAM_PERSONS),
# context = question_context(clock, graph=graph_of(store))
# kept(store, claim) -> Item: make_item(claim=claim) inserted and read back (ALICE's, team:platform)
# cited(store, item, post: str | None, actor="p1", action=SLACK_ANSWER): audit(store, action=action, item_id=item.core.id,
#   actor=actor, related_id=post, now=clock.now)

def test_a_withdrawal_recalls_each_kept_reply_once(store, clock, context):
    item = kept(store, "Deploys happen on Tuesday.")
    cited(store, item, "C0PLATFORM:1700000000.000100")
    cited(store, item, "C0PLATFORM:1700000000.000100", action=SLACK_DISPUTED)   # the same reply
    cited(store, item, "D0ALICE:1700000001.000200", action=SLACK_FLAGGED)
    cited(store, item, None)                                  # an ephemeral reply: no message
    retract(store, item.core.id, person_id="p1", context=context, actor="p1")
    rows = store.list_messages(names_item=item.core.id, kind=MessageKind.APP_REPLY)
    assert [(m.state, m.transport_ref, m.recipients, m.sent_at, m.attempts) for m in rows] == [
        (MessageState.RECALL, "slack:C0PLATFORM:1700000000.000100", ["p1"], None, 0),
        (MessageState.RECALL, "slack:D0ALICE:1700000001.000200", ["p1"], None, 0),
    ]
    assert recall_kept_replies(store, item.core.id, now=clock.now, actor="t") == 0   # idempotent

def test_recall_due_deletes_a_kept_reply_or_lists_it(store, clock, context):
    # forget_item on a cited item, then recall_due through a FakeTransport: the ref is in transport.deleted and
    # the row is DELETED; with transport.undeletable = True the row is UNDELETABLE; with
    # transport.delete_failures = [TransportError("slack:ratelimited")] it stays RECALL with
    # error == "TransportError:slack:ratelimited"

def test_a_recall_records_the_scopes_of_what_each_message_names(store, clock, context):   # ruling R3-1
    # item = kept(store, ...) (team:platform), cited by one kept reply; org = an ACME item; a SENT NOTICE message
    # with item_id=item and included=[item, org]; a SENT NOTICE message with included=[item, ghost],
    # ghost an id with no row and no merged entry. forget_item(store, item.core.id, ...):
    # the notice's RECALL row has named_scopes == ["org:acme", "team:platform"]; the APP_REPLY row's == ["team:platform"];
    # the third row's is None. After recall_due with transport.undeletable = True, each UNDELETABLE row keeps its named_scopes

def test_a_retired_message_records_the_scope_of_what_it_is_about(store, clock):   # ruling R4-1
    # retire_message (inside store.batch()) on SENT rows, each with transport_ref "fake-1":
    # a DISPUTE_THREAD "ruled" message to p3 alone of make_dispute(scope="team:platform") stored by open_dispute
    #   -> named_scopes == ["team:platform"]; its "opened" thread to [p1, p3] -> ["team:platform"]
    # a REVIEW_QUEUE message, source "standup" of opted_in(store) (source_config(): team:platform) -> ["team:platform"]
    # a DISPUTE_THREAD message whose dispute_id has no Dispute, and a REVIEW_QUEUE one of an unknown source -> None
    # a NOTICE message with notice_id set, item_id None and included [] (a CO_CONTRIBUTOR notice's) -> []

def test_a_kept_reply_records_the_scopes_of_every_item_it_cited(store, clock, context):   # rulings R3-1, R4-1
    # one direct-message reply "D0ALICE:1700000001.000200" cited item (team:platform) and mine, a make_item in
    # Scope(kind="person", id="p1") by ALICE: cited(store, item, ref), cited(store, mine, ref)
    # forget_item(store, item.core.id, ...): [row] = list_messages(kind=MessageKind.APP_REPLY);
    # row.included == [item.core.id, mine.core.id]; row.named_scopes == ["person:p1", "team:platform"]
    # forget_item(store, mine.core.id, ...) then writes no second APP_REPLY row
    # a second reply citing another platform item and a ghost id (no row, no merged entry): its row's named_scopes is None

def test_an_item_no_reply_cited_writes_no_row(store, clock, context): ...

def test_a_reply_to_an_erased_asker_is_still_recalled(store, clock, context):     # ruling R10-1
    # bobs = make_item(claim="Budgets close on Friday.", author=BOB, scope=Scope(kind="org", id="acme")), inserted;
    # cited(store, bobs, "D0ALICE:1700000002.000300") (asker p1); store.delete_person("p1", actor="t")
    # forget_item(store, bobs.core.id, ...) returns without raising; [row] = list_messages(kind=MessageKind.APP_REPLY);
    # (row.state, row.recipients, row.transport_ref) == (MessageState.RECALL, ["p1"], "slack:D0ALICE:1700000002.000300");
    # store.get(bobs.core.id, SOLO) is None
def test_a_hold_and_a_decline_recall_them_too(store, clock, context): ...   # compromise_key, then decline

@pytest.mark.parametrize("withdraw", ["forget", "retract", "compromise_key"])
def test_a_reply_recorded_after_the_withdrawal_is_recalled(store, clock, context, withdraw):
    item = kept(store, "Deploys happen on Tuesday.")
    # withdraw first (forget_item, retract, or compromise_key of the item's key with a compromise time before it),
    # and only then the reply's audit row, as record_answer writes it after the withdrawal committed
    cited(store, item, "C0PLATFORM:1700000000.000100")
    cited_scopes = {item.core.id: "team:platform"}
    assert recall_withdrawn_citations(store, cited_scopes, now=clock.now, actor="t") == 1
    [row] = store.list_messages(names_item=item.core.id, kind=MessageKind.APP_REPLY)
    assert (row.state, row.transport_ref, row.named_scopes) == (
        MessageState.RECALL, "slack:C0PLATFORM:1700000000.000100", ["team:platform"])
    assert recall_withdrawn_citations(store, cited_scopes, now=clock.now, actor="t") == 0   # idempotent

def test_a_reply_citing_only_live_items_recalls_nothing(store, clock, context):
    item = kept(store, "Deploys happen on Tuesday.")
    cited(store, item, "C0PLATFORM:1700000000.000100")
    assert recall_withdrawn_citations(store, {item.core.id: "team:platform"}, now=clock.now, actor="t") == 0
    assert store.list_messages(kind=MessageKind.APP_REPLY) == []

# server/tests/test_slack_mentions.py
def test_a_thread_reply_posted_across_a_forget_is_recalled(client, ctx, store, seeded, slack, clock, monkeypatch):
    facts = _ready(ctx, store, slack)
    fact = facts["platform"]
    # handlers.answer wrapped as test_a_member_who_joins_while_the_answer_is_written_makes_it_private does: after
    # the real answer, forget_item(store, fact.core.id, person_id="p1", everyone=False,
    # context=ctx.ingest_context(), actor="p1"), so the forget commits before record_answer writes its rows
    mentioned(client, clock, PLATFORM_QUESTION, "U3")
    [reply] = slack.posted
    [row] = store.list_messages(kind=MessageKind.APP_REPLY)
    assert (row.state, row.item_id, row.transport_ref, row.recipients) == (
        MessageState.RECALL, fact.core.id, f"slack:C0PLATFORM:{reply.ts}", ["p3"])
    assert row.named_scopes == ["team:platform"]

def test_a_mention_that_showed_claims_without_an_answer_is_recallable(client, ctx, store, seeded, slack, clock):
    # fact = _ready(ctx, store, slack)["platform"] (the channel is thread-ready, so answer_mention's own branch runs,
    # not answer_privately); an answer model raising HivewiseError (status "unavailable", citations kept);
    # slack.fail["chat.postEphemeral"] = [user_not_in_channel], so the reply is a direct message
    # mentioned(client, clock, PLATFORM_QUESTION, "U3"); direct = slack.posted[-1]
    # rows(store, "slack_shown") == [(fact.core.id, "p3", f"{direct.channel}:{direct.ts}")]; rows(store) == []

# server/tests/test_slack_answers.py
def test_a_reply_that_showed_claims_without_an_answer_is_recallable(client, ctx, store, seeded, slack, clock):
    with_slack(ctx, slack)
    link_team(store)
    platform_fact = slack_facts(store)["platform"]
    ctx.answerer = _Down()
    asked(client, clock, PLATFORM_QUESTION, "U3", channel="D0A1")
    direct = slack.posted[-1]
    assert rows(store, "slack_shown") == [(platform_fact.core.id, "p3", f"{direct.channel}:{direct.ts}")]
    assert rows(store) == []                                   # the pilot still counts slack_answer only
    forget_item(store, platform_fact.core.id, person_id="p1", everyone=False,
                context=ctx.ingest_context(), actor="p1")
    [row] = store.list_messages(kind=MessageKind.APP_REPLY)
    assert (row.state, row.item_id, row.transport_ref) == (
        MessageState.RECALL, platform_fact.core.id, f"slack:{direct.channel}:{direct.ts}")

def test_an_ephemeral_reply_without_an_answer_writes_no_row(client, ctx, store, seeded, slack, clock):
    with_slack(ctx, slack)
    link_team(store)
    slack_facts(store)
    ctx.answerer = _Down()
    asked(client, clock, PLATFORM_QUESTION, "U3")
    assert len(slack.ephemeral) == 1
    assert rows(store, "slack_shown") == []

# core/tests/test_records.py
# pinned, updated: test_an_outbox_message_holds_ids_and_times_only's set gains "named_scopes", with the comment
# "a scope is an identifier, not text"

def test_an_app_reply_names_its_item_ref_and_one_recipient() -> None:
    # valid: the build above. Each of these raises StoreError: no item_id; no transport_ref; two recipients;
    # state PENDING; state SENT

def test_a_stored_message_without_named_scopes_reads_as_none() -> None:
    # OutboxMessage.model_validate_json of a notice's model_dump_json with the "named_scopes" key removed: named_scopes is None
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL: `MessageKind` has no `APP_REPLY`.

- [ ] **Step 3: Implement**

`recall_kept_replies` reads `store.query_audit(item_id=item_id)` once, `store.list_messages(names_item=item_id, kind=MessageKind.APP_REPLY)` once, and `store.query_audit(related_id=...)` once per row it writes.

- [ ] **Step 4: Bite check**

In the scratchpad copy of `withdrawal.py`, remove the new call from `_withdraw_writes`: every test of `test_kept_replies.py` but `test_an_item_no_reply_cited_writes_no_row`, `test_a_retired_message_records_the_scope_of_what_it_is_about` (which calls `retire_message` directly) and the two `recall_withdrawn_citations` tests (which call it directly) fails. In the scratchpad copy of `ingest_context.py`, make `retire_message` write no `named_scopes`: `test_a_recall_records_the_scopes_of_what_each_message_names` fails. In the same copy, drop the `DISPUTE_THREAD` branch of `named_scopes`: `test_a_retired_message_records_the_scope_of_what_it_is_about` fails. Make `recall_kept_replies` leave `included` empty: `test_a_kept_reply_records_the_scopes_of_every_item_it_cited` fails. In the copy of `store.py`, drop `persons_named`'s `APP_REPLY` clause: `test_a_reply_to_an_erased_asker_is_still_recalled` fails with `ErasedPerson`. In the copy of `answering.py`, drop the `recall_withdrawn_citations` call from `record_answer`: `test_a_thread_reply_posted_across_a_forget_is_recalled` fails. In the same copy, drop the `SLACK_SHOWN` branch from `record_answer`: `test_a_reply_that_showed_claims_without_an_answer_is_recallable` and `test_a_mention_that_showed_claims_without_an_answer_is_recallable` fail; keep the branch and drop the `record_answer` call from `answer_mention`'s unrecorded branch: the mention test alone fails. In the copy of `ingest_context.py`, make `recall_withdrawn_citations` skip a `HELD` row: `test_a_reply_recorded_after_the_withdrawal_is_recalled[compromise_key]` fails.

- [ ] **Step 5: Run the PASS gate**

Expected: PASS. `core/tests/test_failure_vocabulary.py` is unchanged: no new raise site.

- [ ] **Step 6: Commit**

```bash
git add core server
git commit -m "feat(erasure): recall the Slack replies that cited a withdrawn item"
```

### Task 3: The worker deletes recalled Slack replies whenever `[slack]` is configured

`recall_due` runs only with a notifier transport, and deletes a `slack:` ref only when the chain holds a Slack transport. A deployment with the app on and the notifier on email, or off, would never delete a kept reply.

**Files:**
- Modify: `server/hivewise_server/worker.py`
- Test: `server/tests/test_worker.py`

**Interfaces:**
- Consumes (as built): `worker.build_transport(ctx) -> Transport | None`; `worker.tick(ctx, *, connectors, transport, log=..., unbuilt=None) -> TickReport`; `worker.run_loop(ctx, *, connectors, transport, once=False, sleep=..., lock=None, unbuilt=None)`; `worker.run(directory, *, once=False)`; `worker._notify(ctx, report, transport)`; `worker.close_built(connectors, transport)`; `worker.ACTOR`; `ChainTransport(transports)` with `.transports`; `SlackTransport(client, store, *, buttons=False)`, whose `name` is `"slack"`; `hivewise_core.slack.open_slack(config, *, client=None, token_env=None) -> SlackClient` (ConfigError naming the variable when it is unset); `hivewise_core.errors.TransportError`, `RecipientUnreachable`, `TRANSPORT_FAILURE`; `notifier.recall_due`; `TickReport.recalled`, `.enqueued`, `.delivered`, `.errors`; `hivewise_server.testing.with_slack(ctx, fake, channels=None)` (sets `ctx.slack` only); `FakeSlack` (`.posted`, `.deleted`, `.token`); `SlackConfig`; `test_worker.py`'s `_fake_slack_http(monkeypatch, fake) -> list[httpx.Client]`; Task 2's `MessageKind.APP_REPLY`.
- Produces:
  - `worker.build_recall_transport(ctx: ServerContext, transport: Transport | None) -> Transport | None`: `transport` as given when `ctx.config.slack is None`, or when it is a `ChainTransport` already holding a transport named `slack`. Otherwise a `ChainTransport` of `transport`'s own transports (none when it is None) followed by one `SlackTransport(open_slack(ctx.config.slack), ctx.store, buttons=False)`. When the bot token's variable is unset (`open_slack` raises ConfigError) it never raises, so a worker that needed no Slack token before M5a still starts: it returns a `ChainTransport` of `transport`'s own transports followed by one `UnconfiguredSlack()` (the stand-in alone when `transport` is None), and logs one WARNING, `slack replies are not recalled until <variable name> is set`. A `slack:` RECALL row then stays RECALL with error `TransportError:slack:not_configured`, listed as pending, until a worker holding the token deletes it; it is never written UNDELETABLE, which `ChainTransport.delete`'s False for an unconfigured name would do.
  - `worker.UnconfiguredSlack`, a `Transport` whose `name` is `"slack"`: `delete` raises `TransportError("slack:not_configured")`, and `send` raises `RecipientUnreachable("slack:not_configured")`, so a chain falls past it. Both messages match `TRANSPORT_FAILURE`, so `core/tests/test_failure_vocabulary.py` passes unchanged.
  - `tick(..., recall: Transport | None = None)` and `run_loop(..., recall: Transport | None = None)`. In `tick`, with a `transport`, `_notify` recalls through `recall or transport`; with no `transport` and a `recall`, the stage runs `recall_due` alone, in its own `try`, a failure recorded as `recall:<Type>`. Nothing is enqueued or delivered through `recall`.
  - `run` builds it after `build_transport` and closes its clients with `close_built`.

- [ ] **Step 1: Write the failing tests**

```python
# server/tests/test_worker.py — each test sets ctx.config.slack = SlackConfig() (with_slack sets ctx.slack,
# not the config, and the worker ctx fixture has config.slack None), monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN",
# FakeSlack.token) and calls _fake_slack_http(monkeypatch, slack), as test_build_transport_follows_the_config does,
# so the client open_slack builds answers as FakeSlack
def test_a_kept_reply_is_deleted_with_the_notifier_off(ctx, store, slack, clock, monkeypatch):
    # [notifier] transports empty, so build_transport(ctx) is None
    # an APP_REPLY RECALL row with transport_ref "slack:C0PLATFORM:<ts of a message slack.posted>"
    # report = tick(ctx, connectors={}, transport=None, recall=build_recall_transport(ctx, None))
    # assert report.recalled == 1 and the row is DELETED and the post is in slack.deleted
    # assert report.enqueued == 0 and report.delivered is None

def test_an_email_only_notifier_still_deletes_slack_replies(ctx, store, slack, clock, monkeypatch): ...
    # the chain is [email, slack]; a notice still goes out through email, never through slack

def test_a_chain_that_holds_slack_is_returned_as_it_is(ctx, slack, monkeypatch): ...   # `is` identity

def test_no_token_means_a_stand_in_and_one_warning(ctx, slack, monkeypatch, caplog):
    ctx.config.slack = SlackConfig()                      # the config is set; only the variable is missing
    monkeypatch.delenv("HIVEWISE_SLACK_BOT_TOKEN", raising=False)
    # build_recall_transport(ctx, None) is a ChainTransport whose transports are one UnconfiguredSlack;
    # exactly one WARNING, naming the variable
    # then monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", FakeSlack.token) and _fake_slack_http(monkeypatch, slack):
    # the same call returns a ChainTransport whose one transport is a SlackTransport

def test_a_missing_token_leaves_a_kept_reply_pending_until_it_is_set(ctx, store, slack, clock, monkeypatch):
    # [notifier] on email only; the token unset; an APP_REPLY RECALL row with transport_ref "slack:C0PLATFORM:<ts>"
    # tick(ctx, connectors={}, transport=email_chain, recall=build_recall_transport(ctx, email_chain)):
    # the row is still RECALL with error "TransportError:slack:not_configured", never UNDELETABLE
    # then setenv the token, _fake_slack_http(monkeypatch, slack), rebuild the recall transport and tick again:
    # the row is DELETED and the post is in slack.deleted
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL: `build_recall_transport` is not defined.

- [ ] **Step 3: Implement**

- [ ] **Step 4: Bite check**

In the scratchpad copy of `worker.py`, make `tick` ignore `recall` when `transport is None`: the first test fails with `report.recalled == 0`.

- [ ] **Step 5: Run the PASS gate**

- [ ] **Step 6: Commit**

```bash
git add server
git commit -m "feat(worker): delete recalled Slack replies whenever [slack] is configured"
```

### Task 4: The store's lookups and deletes for erasing a person

Spec "Store adapter interface" names `forget_person`. The store's part is eight plain calls and one filter on `query_audit`, the same on every adapter; core composes them (Task 5), as `forget_item` composes `store.forget`. It also holds the erased-persons invariant (ruling R10-1), with three calls on the set (`is_erased`, `erased_person_ids`, `mark_erased`): `delete_person` records the id, and every write that would store it again refuses, inside that write's own transaction.

**Files:**
- Modify: `core/hivewise_core/store.py`, `core/hivewise_core/errors.py`, `core/hivewise_core/memory_store.py`, `adapters/sqlite/hivewise_sqlite/store.py`, `adapters/postgres/hivewise_postgres/store.py`, `harvester/hivewise_harvester/team.py` (`ensure_person` passes `recreate=True`)
- Create: `adapters/sqlite/hivewise_sqlite/migrations/0006_erased_persons.sql`, `adapters/postgres/hivewise_postgres/migrations/0004_erased_persons.sql`
- Test: `core/hivewise_core/testing/contract.py` (a new section, `# --- person erasure ---`, which every adapter's contract class runs); `harvester/tests/test_cli.py` (one new test, `test_ensure_person_re_creates_an_erased_solo_person`); `adapters/sqlite/tests/test_connection.py` (pinned: `apply_migrations(conn) == 5` at lines 39, 61 and 107 becomes `== 6`, `db_version` `"5"` becomes `"6"`, and the table set gains `"erased_persons"`); `adapters/postgres/tests/test_pg_connection.py` (pinned: `== 3` at lines 80, 81 and 103 becomes `== 4`, `_stored_version(...) == "3"` at lines 95 and 219 becomes `"4"`, line 108's `newest migration, 3$` becomes `4$`, and `TABLES` gains `"erased_persons"`, which `READABLE` does not)

**Interfaces:**
- Consumes (as built): `Store` (protocol), `ActingFor._stamped`; `schema.normalise_claim(claim) -> str`; `Author(person_id, display_name, harvester_id)`; `MergedSource` (`entry_id`, `item_id`, `author`, `content_hash`, `signer_key_id`, `ingested_at`, `source`); `Vote` (`item_id`, `principal`, ...); each adapter's `items_signed_by`, `merged_entries_by_key` and `delete_notices_for`, whose reads, ordering and audit calls the new methods mirror; both SQL schemas' `items.author_person_id`, `merged_sources.author_json`, `corroborations.person_id`, `votes(item_id, principal_id, record_json)`, `notices.recipient`, `persons`, `keys`. Every table and column the lookups read exists, and Postgres' `_write` policies are `FOR ALL`; the one new table is `erased_persons`, in the next migration of each adapter (SQLite's latest is `0005_outbox_filters.sql`, Postgres' `0003_outbox_filters.sql`). Each adapter's write transaction as built: memory's `batch` snapshot of every state attribute outside `_NOT_STATE`, SQLite's `_tx()`, Postgres' `_tx(write=True)`, which takes `pg_advisory_xact_lock(HIVEWISE_WRITE_LOCK)` first; `errors.StoreError`; `server/hivewise_server/errors.http_error` answers every `StoreError` 409 `{"error": "StoreError"}`. The person-id fields of the stored records: `SignedCore.author.person_id`, `approval.approver`, `question.asked_by`; `QuestionState.assigned_expert`, `answered_by` (the confirmer, `matching.py:338`, or `matching.AUTO_CLOSER`, `"ingest"`, which names no person); `MergedSource.author.person_id`; `Corroboration.person_id`; `KeyRecord.person_id`; `TokenRecord.owner`, `person_id`; `Dispute.owner`; `Vote.principal.person_id`; `Notice.recipient`; `OutboxMessage.recipients`; `SourceState.owner`, `delegate`. The contract's own names: `make_item`, `make_key`, `ALICE`, `BOB`, `ALICE_HUMAN`, `BOB_HUMAN`, `agent_for`, `_notice`.
- Produces, in `hivewise_core.store`:
  - `normalised_names(names: Iterable[str]) -> frozenset[str]`: `normalise_claim` of each.
  - `authored_by(author: Author, person_id: str, names: frozenset[str]) -> bool`: `author.person_id == person_id`, or `author.person_id is None and normalise_claim(author.display_name) in names`. `names` is already normalised. The one rule every adapter applies.
  - In `hivewise_core.errors`: `class ErasedPerson(StoreError)`, docstring "A write names a person `forget_person` erased. Its message is fixed and names no one; a route answers it as any StoreError." Every raise is `ErasedPerson("the write names an erased person")`.
  - `persons_named(record: Item | SignedCore | QuestionState | KeyRecord | TokenRecord | Dispute | Vote | Notice | OutboxMessage | SourceState | None) -> frozenset[str]`: the person ids the record stores, from the fields listed under Consumes (an `Item` gives its core's three, its `question_state`'s expert and answerer, and every merged entry's and corroboration's person; an `OutboxMessage` gives its `recipients`, until Task 2 makes an `APP_REPLY` row name none); None values are left out, and None names none.
  - `refuse_erased(store: Store, incoming: Iterable[str | None], stored: Iterable[str | None] = ()) -> None`: raises `ErasedPerson` when any id of `incoming`, other than None and the ids in `stored`, is `store.is_erased`. `stored` is what the record being replaced already holds, read in the same transaction, so a write that keeps a person id a row held before the erasure passes. It passes only while that record still exists (ruling R10-2). A re-put of a record the erasure deleted, such as a key after `delete_key`, finds no stored record and is a new write, refused. That covers the outbox's retire and recall of a message addressed to them, a later state change of a question still assigned to them before its reroute, a listed source's digest, and a revoked token's label.
  - **The guard.** Each method below calls `refuse_erased` inside its own write transaction (in the caller's batch when there is one), before its first write, so a refused call writes nothing, not even its audit row. `stored` is that method's stored record, read in the same transaction:

    | Method | `incoming` | `stored` |
    | --- | --- | --- |
    | `put_candidate(item)` | `persons_named(item)` | none |
    | `edit_candidate(item_id, core)` | `persons_named(core)` | the row's core |
    | `approve(item_id, approver)` | `[approver]` | none |
    | `insert(items, ...)` | `persons_named(item)` of each item whose row it would create | none |
    | `merge(..., corroborator, *, author, ...)` | `[corroborator, author.person_id]` | none |
    | `update_question(item_id, state, ...)` | `persons_named(state)` | the row's `question_state` |
    | `put_key(key, ...)` | `persons_named(key)` | the stored key of that id |
    | `put_token(token, ...)` | `persons_named(token)` | the stored token of that id |
    | `open_dispute(dispute, ...)` | `persons_named(dispute)` | none |
    | `update_dispute(dispute_id, *, owner, ...)` | `[owner]` when it is a person id | the stored dispute |
    | `record_vote(item_id, principal, ...)` | `[principal.person_id]` | that principal's stored vote on the item |
    | `put_notice(notice, ...)` | `persons_named(notice)` | the stored notice of that id |
    | `put_message(message, ...)` | `persons_named(message)` (none for an `APP_REPLY`, Task 2) | the stored message of that id |
    | `put_source_state(state, ...)` | `persons_named(state)` | the stored state of that name |

    No other write stores a person id: `mark_erased` (it stores ids in the set, not in a record), `revoke_key`, `revoke_token`, `dismiss_notice`, `close_dispute`, `update_state`, `link`, `unlink`, `unmerge`, the deletes, `put_tombstone`, `set_cursor`, `put_needs_review` and `append_audit` are unguarded. An audit row's actor may be an erased person, as a refusal's is.
  - On `Store`, none taking a reader (core's erasure checks, as `items_signed_by` is):

    ```python
    def items_of_person(self, person_id: str, *, names: Collection[str] = ()) -> list[Item]:
        """Every item, of any status, by id, with every link: those `authored_by` the person
        (`names` are their speaker names, as given), and those in scope `person:<person_id>`."""
    def merged_sources_of_person(
        self, person_id: str, *, names: Collection[str] = ()
    ) -> list[tuple[str, MergedSource]]:
        """(target id, entry) of every merged source whose recorded author is `authored_by`
        the person, in the order merge appended them across every target."""
    def corroborations_of_person(self, person_id: str) -> list[tuple[str, str]]:
        """(target id, entry id) of every corroboration by the person, in merge order."""
    def votes_of(
        self, principal_ids: Collection[str], *, person_id: str | None = None
    ) -> list[Vote]:
        """Every vote, on any item, whose principal's id is in `principal_ids` or, when
        `person_id` is given, whose principal's person is that person; by item id, then
        principal id. No ids and no person lists none."""
    def delete_vote(self, item_id: str, principal_id: str, *, actor: str) -> bool:
        """Remove that one vote; whether a row went. Audited `delete_vote` with the item id,
        only when one went."""
    def delete_notices_to(self, recipient: str, *, actor: str) -> int:
        """Delete every notice addressed to `recipient`, dismissed or not; how many. Audited
        `delete_notices_to` with item_id None and the recipient as related_id."""
    def delete_person(self, person_id: str, *, actor: str) -> bool:
        """Remove the person record and, in the same transaction, add the id to the
        erased-persons set; whether a row went (the set gains the id only then). Audited
        `delete_person` with item_id None and the id as related_id, only when one went.
        Nothing else is touched."""
    def is_erased(self, person_id: str) -> bool:
        """Whether the id is in the erased-persons set: `delete_person` removed it and no
        `put_person` has stored it since. Durable: SQLite and Postgres keep it in the
        `erased_persons` table, the memory store in an `_erased: set[str]` state attribute,
        which `batch` snapshots with the rest."""
    def erased_person_ids(self) -> list[str]:
        """Every id in the erased-persons set, sorted; read under the store's own authority.
        An operator export carries it (M5b)."""
    def mark_erased(self, person_ids: Collection[str], *, actor: str) -> int:
        """Add each id that has no stored Person record to the erased-persons set; how many
        were added (an id already in the set, or with a Person record, is left as it is).
        Each id must be one line of 1 to 64 characters with no control or format character
        (`one_line_safe(id) == id`). Otherwise the call raises
        `StoreError("mark_erased refuses an id that is not one line")` before any write,
        naming no id. Deletes nothing. Audited `mark_erased` with item_id None and the id as related_id,
        once per id added. Only an operator restore calls it (M5b), after every record and
        item, so the records the erasure kept arrive as exported."""
    def delete_key(self, key_id: str, *, actor: str) -> bool:
        """Remove the key record; whether a row went. Audited `delete_key` with item_id None
        and the key id as related_id, only when one went."""
    def query_audit(
        self, *, item_id: str | None = None, since: datetime | None = None,
        related_id: str | None = None,
    ) -> list[AuditEvent]:
        """As built, and with `related_id` only the rows holding that related id, in order."""
    ```

    The SQL adapters filter `related_id` in the query (Postgres in `_query_audit`); no index is added (decision 15's reasoning: it is read only when a withdrawn item was cited by a kept reply).
  - `put_person(self, person: Person, *, actor: str, recreate: bool = False) -> None` on `Store` and every adapter (ruling R10-2). It raises `ErasedPerson` for an id `is_erased` holds unless `recreate` is True. With `recreate=True` it stores the person and removes the id from the set, in its own transaction. Only `team.ensure_person` (`harvester/hivewise_harvester/team.py:65`) passes it, for `[solo]`; this task makes that one-line change. Every other caller keeps the default as built: sign-in (`identity.py`, which mints a new id for a new person), the persons PATCH (`routes/persons.py:259`, `:306`) and Slack linking (`slack/link.py:204`, `:207`). So one of those that read a Person before an erasure and stores it after answers 409. The audit row is unchanged.
  - The migrations: SQLite `0006_erased_persons.sql`, `CREATE TABLE IF NOT EXISTS erased_persons (person_id TEXT PRIMARY KEY)`, with a header comment in `0005`'s style ("version 6: ... New table only; every row stays as it is"). Postgres `0004_erased_persons.sql`, `CREATE TABLE erased_persons (person_id TEXT COLLATE "C" PRIMARY KEY)`, `ENABLE` and `FORCE ROW LEVEL SECURITY`, and one policy, `erased_persons_write ON erased_persons FOR ALL`, with `USING` and `WITH CHECK` exactly as `persons_write`'s; no `_read` policy, since no reader-taking call reads it, and no `GRANT`, since `grant_app_role` grants every table on each open.

- [ ] **Step 1: Write the failing contract tests**

```python
# core/hivewise_core/testing/contract.py, in StoreContract
UNLINKED = Author(person_id=None, display_name="Alice A.", harvester_id="source:standup")

def test_items_of_person_finds_authored_named_and_own_scope_rows(self, store, clock):
    mine = make_item()                                                   # ALICE, team:platform
    queued = make_item(Status.CANDIDATE, claim="A queued claim.")        # ALICE's candidate
    spoken = make_item(claim="Said in standup.", author=UNLINKED)
    namesake = make_item(claim="A namesake's.", author=Author(person_id="p9", display_name="Alice A.", harvester_id="h9"))
    in_my_scope = make_item(claim="In my scope.", scope=Scope(kind="person", id="p1"), author=BOB)
    bobs = make_item(claim="Bob's.", author=BOB)
    store.put_candidate(queued)
    store.insert([mine, spoken, namesake, in_my_scope, bobs], actor="t")
    found = [i.core.id for i in store.items_of_person("p1", names=["ALICE  a."])]   # normalised
    assert found == sorted([mine.core.id, queued.core.id, spoken.core.id, in_my_scope.core.id])
    assert [i.core.id for i in store.items_of_person("p1")] == sorted(
        [mine.core.id, queued.core.id, in_my_scope.core.id])
    assert store.items_of_person("nobody") == []

def test_items_of_person_has_no_cap(self, store):
    # 12 items by ALICE, each its own claim (SearchQuery's default k is 10): all 12 ids come back

def test_merged_sources_and_corroborations_of_person(self, store, clock):
    # two targets by BOB; ALICE's entry merged into each (store.merge(..., corroborator="p1", author=ALICE, ...)),
    # an UNLINKED entry into the first, a third person's into the second
    # merged_sources_of_person("p1") == [(first.id, alice's entry), (second.id, alice's entry)] in merge order
    # with names=["Alice A."] the UNLINKED entry joins, in its merge position
    # corroborations_of_person("p1") == [(first.id, e1), (second.id, e2)]

def test_votes_of_and_delete_vote(self, store, clock):
    # votes on one item by ALICE_HUMAN, agent_for("p1"), Principal(id="bot:TOK", person_id=None, kind="agent"), BOB_HUMAN
    # votes_of(["bot:TOK"], person_id="p1") names the first three, by principal id; votes_of([]) == []
    # delete_vote(item, "bot:TOK", actor="t") is True, then False; list_votes lacks it
    # the audit holds exactly one ("t", "delete_vote", item, None)

def test_delete_notices_to_delete_person_and_delete_key(self, store, clock):
    # two notices to p1 (one dismissed), one to p2: delete_notices_to("p1", actor="t") == 2; p2's stays
    # delete_person("p1", actor="t") is True then False; get_person is None; list_persons lacks p1;
    # is_erased("p1") is True and is_erased("p2") is False; delete_person("ghost") is False and is_erased("ghost") False
    # delete_key(key.key_id, actor="t") is True then False; get_key is None
    # audit rows, in order: ("t","delete_notices_to",None,"p1"), ("t","delete_person",None,"p1"), ("t","delete_key",None,key_id)

def test_query_audit_filters_by_related_id(self, store, clock):
    # three audit rows (ingest_context.audit): ("slack_answer", item a, related "C1:1"), ("slack_answer", item b,
    # related "C1:1"), ("slack_answer", item a, related "C1:2"): query_audit(related_id="C1:1") holds a's and b's
    # first rows, in order; query_audit(related_id="none") == []; query_audit(item_id=a, related_id="C1:2") is the third

def test_person_deletes_roll_back_with_their_batch(self, store, clock):
    # inside `with pytest.raises(RuntimeError), store.batch():` delete a vote, the notices, the person and a key,
    # then raise: all four are back, no audit row of the four remains, and is_erased("p1") is False

# Each builds one fresh record naming p1 (ALICE) in the field its row of the guard table names, over a row
# the setup made before the erasure when the method needs one (a BOB candidate for edit_candidate and approve,
# a BOB open question for update_question, a dispute owned by p2 for update_dispute, BOB's item for
# record_vote and merge; for put_token_owner, a bot owned by p2 re-put with owner p1; for put_message, a new NOTICE
# message to p1; for update_question_answered_by, the BOB open question re-put with answered_by="p1").
ERASED_WRITES = ["put_candidate", "edit_candidate", "approve", "insert", "merge_author", "merge_corroborator",
                 "update_question", "update_question_answered_by", "put_key", "put_token_owner", "put_token_person", "open_dispute",
                 "update_dispute", "record_vote", "put_notice", "put_message", "put_source_state"]

@pytest.mark.parametrize("write", ERASED_WRITES)
def test_a_write_naming_an_erased_person_is_refused(self, store, clock, write):       # ruling R10-1
    # the setup, then store.delete_person("p1", actor="t"); assert store.is_erased("p1")
    with pytest.raises(ErasedPerson):
        _erased_write(store, write, clock)          # the module-level builder, one branch per name above
    assert store.query_audit()[-1].action == "delete_person"   # the refused call wrote nothing, its audit row neither
    # and the same call inside `with store.batch():` raises ErasedPerson too, with nothing written

def test_a_write_keeping_an_erased_persons_stored_id_passes(self, store, clock):
    # before the erasure: a SENT NOTICE message to p1, a BOB open question assigned_expert "p1", a SourceState
    # owned by p1. After delete_person("p1"): put_message(that message, state RECALL), update_question(the
    # question, its state with one more escalation) and put_source_state(that state, a new digest) each pass
    # and are stored; put_message of a new message id to p1 raises ErasedPerson

def test_a_re_put_of_a_record_the_erasure_deleted_is_refused(self, store, clock):     # ruling R10-2
    # key = make_key("p1"); put_key(key); then, as forget_person's batch does, delete_key(key.key_id) and
    # delete_person("p1"); put_key(key) raises ErasedPerson and get_key(key.key_id) is None

def test_put_person_without_recreate_is_refused(self, store, clock):                 # ruling R10-2
    # delete_person("p1"); put_person(ALICE's Person, actor="t") raises ErasedPerson; get_person("p1") is None
    # and is_erased("p1") is still True

def test_put_person_re_creates_an_erased_person(self, store, clock):
    # delete_person("p1"), then put_person(ALICE's Person, actor="t", recreate=True): is_erased("p1") is False,
    # and put_key(make_key("p1")) and put_candidate of an ALICE candidate are stored
    assert not store.is_erased("nobody")

def test_erased_person_ids_lists_the_set_and_mark_erased_restores_it(self, store, clock):
    # put ALICE's and BOB's Persons; delete_person("p1"): erased_person_ids() == ["p1"]; then
    # put_person(ALICE's Person, actor="t", recreate=True): erased_person_ids() == []
    # on a fresh store: mark_erased(["p3", "p1"], actor="t") == 2, then == 0; erased_person_ids() == ["p1", "p3"];
    # put_key(make_key("p1")) raises ErasedPerson; with BOB's Person stored, mark_erased(["p2"], actor="t") == 0
    # and is_erased("p2") is False; the audit holds ("t", "mark_erased", None, "p1") and ("t", "mark_erased", None, "p3")
    # mark_erased(["a\nb"], actor="t") raises StoreError; erased_person_ids() is unchanged and no audit row is added
```

```python
# harvester/tests/test_cli.py, beside test_ensure_person_follows_an_edited_display_name_and_scope
def test_ensure_person_re_creates_an_erased_solo_person(tmp_path):                     # ruling R10-2
    # run("init", ...); solo = open_solo(tmp_path); team.ensure_person(solo); solo.store.delete_person("solo",
    # actor="t"); then team.ensure_person(solo) == Person(person_id="solo", display_name="Me", admin=True),
    # solo.store.is_erased("solo") is False, and _put_person_events(solo) == 2
```

```python
# adapters/sqlite/tests/test_connection.py
def test_the_erased_persons_set_survives_a_reopen(tmp_path):
    # a SqliteStore on tmp_path / "kb.sqlite": put_person, then delete_person("p1"); close; reopen the file:
    # is_erased("p1") is True, and put_key(make_key("p1")) raises ErasedPerson
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL on every adapter: `AttributeError: 'MemoryStore' object has no attribute 'items_of_person'`.

- [ ] **Step 3: Implement on the three adapters**

The SQL adapters select the linked rows by `author_person_id`, and the own-scope rows by `scope`, in the query, and filter the unlinked rows (`author_person_id IS NULL`) in Python through `authored_by`, since the normalisation is `normalise_claim`'s. Each read runs under the store's own authority, as `items_signed_by` does. mypy's `_conforms: type[Store]` line in each adapter is the check that all eleven exist. The guard is the one `refuse_erased` call per method of the guard table, after the method's stored-record read and before its first write. On Postgres it runs inside `_tx(write=True)`, so the writer lock is held: a write that waited on the lock behind an erasure's batch sees the id the batch added.

- [ ] **Step 4: Bite check**

In the scratchpad copy of `memory_store.py`, make `items_of_person` drop the `person:<id>` scope clause, then make it match a linked author by name: `test_items_of_person_finds_authored_named_and_own_scope_rows` fails each time. Make `query_audit` ignore `related_id`: `test_query_audit_filters_by_related_id` fails. Drop the `refuse_erased` call from `record_vote`: `test_a_write_naming_an_erased_person_is_refused[record_vote]` fails. Make `put_person` leave the id in the set: `test_put_person_re_creates_an_erased_person` fails. Make `put_person` ignore `recreate`, storing and clearing without it: `test_put_person_without_recreate_is_refused` fails. Make `put_key` pass the incoming key's ids as `stored`: `test_a_re_put_of_a_record_the_erasure_deleted_is_refused` fails. Pass no `stored` from `put_message`: `test_a_write_keeping_an_erased_persons_stored_id_passes` fails. Make `mark_erased` add an id that holds a Person record: `test_erased_person_ids_lists_the_set_and_mark_erased_restores_it` fails.

- [ ] **Step 5: Run the PASS gate**

Expected: PASS on memory, SQLite (both contract classes) and Postgres.

- [ ] **Step 6: Commit**

```bash
git add core adapters harvester
git commit -m "feat(store): the lookups and deletes erasing a person needs, and the erased-person guard, on every adapter"
```

### Task 5: `forget_person`: everything the person wrote

Spec "`kb forget --person <id>`": every item they authored, every source of theirs merged into other items, resolved before the Person record is deleted; tombstones under every author key; corroborators notified.

**Files:**
- Create: `core/hivewise_core/erasure.py`, `core/hivewise_core/testing/erasure.py` (the shared erasure test helpers: `CAROL`, `SPOKEN`, `kept`, `blocked`, `context`, as Step 1 defines them; Task 6 adds `snapshot`, Task 10 adds `ErasureContract`; Tasks 6, 7 and 10 import them and define none)
- Modify: `core/hivewise_core/scopes.py`
- Test: `core/tests/test_erasure_person.py` (new), `core/tests/test_scopes.py`

**Interfaces:**
- Consumes (as built), from `hivewise_core.withdrawal`: `_withdraw_writes(store, item_id, *, context, actor, remove) -> tuple[T, WithdrawalReport, list[str]]` (its third value is the ids to re-check; its report's `restored` lists what it restored); `_decline_writes(store, item_id, *, runner, context, actor) -> tuple[WithdrawalReport, list[str]]`; `_co_contributor_notices(store, item, *, runner, context, actor) -> list[str]`; `_unmerge(store, entries, *, context, actor)`, which recomputes each target's trust; `_forget_tombstones(store, item_id, content_hash, author, *, everyone) -> int`; `recheck_all(store, item_ids, *, context, actor) -> tuple[list[str], list[str]]`. From elsewhere: `ingest_context.IngestContext`, `INGEST_READER`, `audit(store, *, action, item_id, actor, now, related_id=None)`, `recall_for_item`, `tombstoned(store, item) -> bool`; `records.author_keys(author)`, `keyed_hash(secret, content_hash, author_key)`, `TombstoneKind.FORGET`, `Person` (`identities.speaker_names`), `KeyRecord`, `TokenRecord`, `Vote`; `schema.normalise_claim`, `Status`, `Item`, `MergedSource`, `Author`; `Store` with Task 4's methods, and `Store.list_keys(person_id)`, `Store.items_signed_by(key_id, *, ingested_after=None)`, `Store.forget(item_id, *, actor, everyone=False)`, `Store.discard_candidate(item_id, *, actor)`, `Store.delete_item(item_id, *, actor)`, `Store.delete_notices_for(item_id, *, actor)`, `Store.put_tombstone(item_id, keyed_hash, kind)`, `Store.get_meta().secret`; `errors.NotFound`, `NotAuthorised`; `ScopeGraph.is_admin(person_id)`. Test helpers: `hivewise_core.testing.sources.speaker_persons()`, `graph_of(store)`; `hivewise_core.testing.questions.question_context`; `hivewise_core.testing.factories`.
- Produces:
  - `ScopeGraph.without(self, person_id: str) -> ScopeGraph`: the same graph with that person in no scope and no longer known (`is_admin` False, `readers_of` never naming them). An unknown id returns an equal graph.
  - In `hivewise_core.erasure`:

    ```python
    class PersonPlan(BaseModel):
        """What erasing the person will touch, read before anything is written."""
        person: Person
        authored: list[Item]                        # items_of_person, by id
        merged: list[tuple[str, MergedSource]]      # theirs, in targets that are not `authored`
        merged_on_authored: list[tuple[str, MergedSource]]   # theirs, in targets that are `authored`
        corroborations: list[tuple[str, str]]       # theirs, in targets that are not `authored`
        held_signed: list[Item]                     # HELD, signed by a key of theirs, not `authored`
        keys: list[KeyRecord]
        tokens: list[TokenRecord] = []              # Task 6 fills these three
        votes: list[Vote] = []
        sources_owned: list[str] = []

    class PersonErasure(BaseModel):
        """What one `forget_person` did: ids and counts, unfiltered. Core's own result; a
        caller shows it only through Task 7's views."""
        person_id: str
        forgotten: list[str]                # rows erased with tombstones, by id
        discarded: list[str]                # candidate and expired rows, by id
        unmerged: list[tuple[str, str]]     # (target id, merged item id)
        merged_forgotten: list[tuple[str, str]]   # (authored target id, their merged item id), stoned with the row
        declined: list[str]                 # held items their keys signed and they did not write
        found_in_batch: list[str]           # erased ids the in-batch read found and the given plan did not
        tombstones: int
        restored: list[str]
        rechecked: list[str]
        deferred: list[str]
        notified: list[str]                 # co-contributors sent a notice, in write order
        keys: list[str] = []                # Task 6 fills these eight
        tokens: list[str] = []
        votes: int = 0
        notices: int = 0
        retired: list[str] = []
        questions_rerouted: list[str] = []
        disputes_rerouted: list[str] = []
        sources_owned: list[str] = []
        reroute_deferred: bool = False      # Task 6: a reroute after the batch failed

    def authorise_person_erasure(
        store: Store, person_id: str, *, runner: str, context: IngestContext, actor: str
    ) -> Person: ...
    def resolve_person(store: Store, person: Person) -> PersonPlan: ...
    def union_plans(first: PersonPlan, second: PersonPlan) -> PersonPlan: ...
    def person_stones(
        store: Store, item_id: str, content_hash: str, person: Person, author: Author
    ) -> int: ...
    def forget_person(
        store: Store, person_id: str, *, runner: str, context: IngestContext, actor: str,
        plan: PersonPlan | None = None,
    ) -> PersonErasure: ...
    ```
  - `authorise_person_erasure`: the runner must be the person or an admin of `context.graph`. Anyone else gets `NotAuthorised`, audited `refused_forget_person` outside any batch, with `related_id` the person's id only when that person is stored (so no caller text reaches the log). An authorised runner naming no stored person gets `NotFound`, unaudited. It writes nothing else.
  - `resolve_person`: reads only. `authored = store.items_of_person(id, names=person.identities.speaker_names)`; `merged` and `merged_on_authored` both come from one `store.merged_sources_of_person(id, names=person.identities.speaker_names)` read, so an unlinked speaker-name entry ingest merged into someone else's item is theirs too (the spec's "authored"); `merged` and `corroborations` leave out every target in `authored`, and `merged_on_authored` holds exactly the pairs of that read whose target is in `authored`; `keys = store.list_keys(id)`; `held_signed` is each `store.items_signed_by(key.key_id)` row that is `HELD` and not in `authored`, once, by id.
  - `person_stones`: a `FORGET` tombstone at `content_hash` under each of `person:<person id>`, `name:<normalise_claim(author.display_name)>` and `name:<normalise_claim(n)>` for each speaker name, less `author_keys(author)`, which the row's own forget already wrote; how many it wrote.
  - `union_plans`: each list of `first`, then the entries of `second` it lacks, compared by item id (`authored`, `held_signed`), by entry id (`merged`, `merged_on_authored`), by pair (`corroborations`), by key id, by token id, by (item id, principal id) for votes, by name for `sources_owned`; `person` is `second`'s.
  - `forget_person`: `authorise_person_erasure`, then `plan or resolve_person(...)`, then **one batch**. Its first act is to read the person again (`store.get_person`; `NotFound` when gone) and `resolve_person` again inside the batch, since on Postgres the writer lock is taken only when the batch starts and a push, a harvest or a `kb_add` may have committed since the plan was read (as `compromise_key` reads `items_signed_by` inside its batch). It erases `union_plans(plan, fresh)`; every erased id the fresh read found and `plan` did not goes into `found_in_batch`. Every write is in the context of the team without the person (`dataclasses.replace(context, graph=context.graph.without(person_id))`), in this order:
    1. each `authored` item, by id, read again and skipped when it has no row: a `CANDIDATE` is `discard_candidate`d and an `EXPIRED` one `delete_item`d, each after `recall_for_item` and followed by `delete_notices_for`; any other status goes through `_withdraw_writes` whose `remove` first writes, for each merged item id among the `merged_on_authored` entries on that row (one group per id: `merge` writes one `MergedSource` per source, so a two-source item has two entries with one `item_id`; the entry's fields below are the group's first), `_forget_tombstones(store, entry.item_id, entry.content_hash, entry.author, everyone=False)` and `person_stones(store, entry.item_id, entry.content_hash, person, entry.author)`, audited `forget_merged` with the entry's item id and the target as `related_id`, the pair in `merged_forgotten` (ingest merges a duplicate under the incoming item's own hash, and a self-restatement with `corroborator=None`, so the row's own stones do not cover it); then `store.forget(id, actor=actor, everyone=False)`, `person_stones(...)`, `store.delete_notices_for`, `_co_contributor_notices(store, item, runner=runner, ...)`;
    2. the `merged` entries the in-batch read still finds (its target still has a row and still holds that entry, as `fresh.merged` does), grouped by (target id, merged item id): per group one `_unmerge` of all its entry ids, then one `_forget_tombstones(store, entry.item_id, entry.content_hash, entry.author, everyone=False)` and one `person_stones` (from the group's first entry), one `forget_merged` audit row with the merged item's id and the target as `related_id`, and one pair in `unmerged`; then each of their `corroborations` that `fresh.corroborations` holds, through `_unmerge`;
    3. each `held_signed` item still `HELD` (in `fresh.held_signed`) through `_decline_writes(..., runner=runner)`: no tombstone. Anything steps 2 and 3 skip is left out of `unmerged` and `declined`;
    4. Task 6's steps;
    5. `audit(action="forget_person", item_id=None, related_id=person_id)`.

    After the batch commits, `recheck_all` over the gathered ids, sorted, in that same context. `tombstones` counts every stone written. Task 5 leaves the Person record in place; Task 6 removes it.

- [ ] **Step 1: Write the failing tests**

```python
# core/tests/test_erasure_person.py
# fixtures: clock; store (params "memory", "sqlite": SqliteStore(":memory:", FakeEmbedder(16), clock=clock)),
#   seeded with speaker_persons()
# in hivewise_core.testing.erasure, imported here (Task 6's snapshot is added there too):
# context(store, clock, owners=None) = question_context(clock, graph=graph_of(store), owners=owners)
# CAROL = Author(person_id="p3", display_name="Carol", harvester_id="h3")
# SPOKEN = Author(person_id=None, display_name="carol c.", harvester_id="source:standup")
# PLATFORM, ACME as hivewise_core.testing.scope_leaks names them
# kept(store, claim, *, author=CAROL, scope=PLATFORM, status=Status.ACTIVE) -> Item   (insert, then read back)
# blocked(store, claim, author, scope=PLATFORM) -> bool: tombstoned(store, make_item(claim=claim, author=author, scope=scope))

def test_everything_they_wrote_goes_and_is_blocked(store, clock):
    a = kept(store, "Carol's platform claim.")
    b = kept(store, "Carol's org claim.", scope=ACME)
    alices = kept(store, "Alice's claim.", author=ALICE)
    done = forget_person(store, "p3", runner="p3", context=context(store, clock), actor="p3")
    assert done.forgotten == sorted([a.core.id, b.core.id])
    assert store.get(a.core.id, SOLO) is None and store.get(alices.core.id, SOLO) is not None
    assert blocked(store, "Carol's platform claim.", CAROL)
    assert not blocked(store, "Carol's platform claim.", ALICE)        # another author may add it
    actions = [(e.action, e.item_id, e.related_id) for e in store.query_audit()]
    assert ("forget_person", None, "p3") in actions and ("forget", a.core.id, None) in actions

def test_a_name_matches_only_unlinked_authors(store, clock):              # Review Focus 2
    store.put_person(Person(person_id="p9", display_name="Carol C.", teams=["platform"], org="acme"), actor="seed")
    spoken = kept(store, "Said by an unlinked Carol C.", author=SPOKEN)
    linked = kept(store, "Said by another Carol C.", author=Author(person_id="p9", display_name="Carol C.", harvester_id="h9"))
    kept(store, "Carol's own platform claim.")                  # CAROL: linked, display name "Carol"
    done = forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert spoken.core.id in done.forgotten and store.get(linked.core.id, SOLO) is not None
    assert blocked(store, "Said by an unlinked Carol C.", Author(person_id=None, display_name="CAROL C.", harvester_id="x"))
    assert blocked(store, "Said by an unlinked Carol C.", Author(person_id="p3", display_name="Renamed", harvester_id="h3"))
    # her own claim, re-harvested unlinked under her confirmed speaker name by another harvester, is blocked (decision 3)
    assert blocked(store, "Carol's own platform claim.", Author(person_id=None, display_name="Carol C.", harvester_id="source:standup"))
    # under a Slack profile name she never confirmed, it is not (decision 3's accepted cost)
    assert not blocked(store, "Carol's own platform claim.", Author(person_id=None, display_name="Carol Carter", harvester_id="source:standup"))

def test_their_merged_entries_leave_other_items(store, clock):
    # alice's target with a merged entry by CAROL (corroborator "p3") and one by BOB:
    # after, the target keeps bob's entry only, corroborated_by lacks p3, and
    # trust == compute_trust(target, store.list_votes(target id), authority=context.source_authority)
    # done.unmerged == [(target id, carol's merged item id)]; that merged id's claim is blocked for CAROL
    # carol's merged item carries two sources (store.merge with both), so the target held two entries of one item_id:
    # the pair is in done.unmerged once, the audit holds one ("forget_merged", that id, target id), and
    # done.tombstones counts one set of stones for it

def test_their_speaker_name_entries_leave_other_items(store, clock):
    target = kept(store, "Alice's platform claim.", author=ALICE)
    spoken = make_item(claim="Said in standup, restated.", author=SPOKEN)
    store.merge(target.core.id, spoken.core.id, spoken.core.sources, None, author=SPOKEN,
                content_hash=spoken.content_hash, signer_key_id=None, actor="t")
    done = forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    after = store.get(target.core.id, SOLO)
    assert after is not None and spoken.core.id not in [e.item_id for e in after.merged_sources]
    assert (target.core.id, spoken.core.id) in done.unmerged
    assert blocked(store, "Said in standup, restated.", SPOKEN)

def test_their_own_entries_merged_into_their_rows_stay_blocked(store, clock):
    a = kept(store, "Carol's platform claim.")
    b = make_item(claim="Carol's restatement, in other words.", author=CAROL)
    store.merge(a.core.id, b.core.id, b.core.sources, None, author=CAROL, content_hash=b.content_hash,
                signer_key_id=None, actor="t")
    done = forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert blocked(store, "Carol's restatement, in other words.", CAROL)
    assert done.merged_forgotten == [(a.core.id, b.core.id)]
    actions = [(e.action, e.item_id, e.related_id) for e in store.query_audit()]
    assert ("forget_merged", b.core.id, a.core.id) in actions

def test_an_item_written_after_the_plan_is_erased_and_listed(store, clock, monkeypatch):
    # wrap store.batch so that, on entry, it first inserts a new CAROL item (as a push committing between
    # the resolve and the batch would); forget_person with no plan:
    # the late item has no row, blocked(its claim, CAROL), and its id is in done.forgotten and done.found_in_batch

def test_candidates_and_expired_rows_go_without_a_stone(store, clock):
    # CAROL's candidate and expired rows are gone, in done.discarded, and not blocked(...)

def test_held_items_follow_who_wrote_them(store, clock):
    # p3's key signed two HELD items: one CAROL wrote (forgotten, blocked) and one ALICE wrote
    # (in done.declined, row gone, not blocked)

def test_their_own_scope_is_emptied(store, clock):
    # an item BOB wrote in person:p3 is in done.forgotten

def test_corroborators_are_notified_and_may_add_their_own(store, clock):
    # CAROL's item holds a merged entry by ALICE: done.notified == ["p1"]; alice's CO_CONTRIBUTOR notice carries
    # her own entry's link and no item_id; alice's copy is not blocked

def test_what_they_superseded_and_answered_is_undone(store, clock):
    # an item CAROL's superseded is ACTIVE again and in done.restored; a question her item answered is ACTIVE

def test_only_the_person_or_an_admin_may(store, clock):
    with pytest.raises(NotAuthorised):
        forget_person(store, "p3", runner="p1", context=context(store, clock), actor="p1")
    last = store.query_audit()[-1]
    assert (last.action, last.actor, last.related_id) == ("refused_forget_person", "p1", "p3")
    with pytest.raises(NotAuthorised):                       # an unknown id, from someone with no authority
        forget_person(store, "ghost", runner="p1", context=context(store, clock), actor="p1")
    assert store.query_audit()[-1].related_id is None        # caller text never reaches the log
    with pytest.raises(NotFound):
        forget_person(store, "ghost", runner="p0", context=context(store, clock), actor="p0")
    # nothing of p3's changed

# core/tests/test_scopes.py
def test_without_removes_a_person_from_every_scope() -> None:
    graph = team_graph().without("p1")
    assert graph.readers_of("team:platform") == {"p3"}
    assert not graph.can_read("p1", "team:platform") and not team_graph().without("p0").is_admin("p0")
    assert team_graph().without("ghost").readers_of("org:acme") == {"p1", "p2", "p3"}
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL: no module `hivewise_core.erasure`.

- [ ] **Step 3: Implement**

- [ ] **Step 4: Bite check**

In the scratchpad copy of `erasure.py`: drop `person_stones` from the row path (the `blocked` assertions under `Renamed` and under `Carol C.` by `source:standup` in `test_a_name_matches_only_unlinked_authors` fail); route a candidate through `store.forget` (`test_candidates_and_expired_rows_go_without_a_stone` fails); skip the `merged_on_authored` stones (`test_their_own_entries_merged_into_their_rows_stay_blocked` fails); skip the in-batch `resolve_person` (`test_an_item_written_after_the_plan_is_erased_and_listed` fails); call `merged_sources_of_person` without `names` (`test_their_speaker_name_entries_leave_other_items` fails).

- [ ] **Step 5: Run the PASS gate**

- [ ] **Step 6: Commit**

```bash
git add core
git commit -m "feat(erasure): forget_person erases what a person wrote"
```

### Task 6: `forget_person`: the person's record, keys, tokens, votes, notices and duties, and the writes in flight

The spec's "Person record and keys" row, every clause. The in-batch re-resolve of Task 5 covers only a write that commits before the erasure's batch starts. A write that resolved the person before a model call and commits after the erasure (on Postgres it waits on the writer lock, then lands) must not write anything of theirs. Task 4's store guard refuses every such write with `ErasedPerson` (ruling R10-1). This task handles the paths where a raise would be wrong, because it would fail someone else's write or answer a harvest with an error. Four paths read the person before a model call and must degrade rather than raise: the worker harvest (`sources._SourceHarvest._document`, then `_queue`), ingest (step 1 in the first batch only), `kb_feedback` (the screen, then `record_vote`) and `kb_add` (the screen, then `put_candidate`, in no batch). Four more route to the person or notify them from a graph read before the erasure: `post_notice`, `disputes.open_or_join`, `_ingest_question`'s `assign_expert` and `kb_ask`'s flagged reviewer. The rest (`kb_ask`'s flagged `put_candidate` of an erased asker, `disputes.rule`, and Task 8's enrolment and token writes) need no change: the store's refusal reaches the caller as a `StoreError`. Each path gets a race test. An unlinked author (`person_id` None) whose display name is one of their speaker names is theirs too (decision 2, Task 5's `SPOKEN`), but carries no id for the store's guard or `erased_person` to refuse, and once the Person record is deleted nothing stored holds those names. So ingest also rejects a candidate whose row was removed while it was in flight (`candidate_gone`), and the harvest also skips an unlinked candidate named by a speaker name of a person it read before the model call and who is now erased.

**Files:**
- Modify: `core/hivewise_core/erasure.py`, `core/hivewise_core/testing/erasure.py` (adds `snapshot(store) -> object`, the state Step 1's atomicity test compares, `ErasingCompleter` and `Contradicting`), `core/hivewise_core/ingest_context.py` (`erased_person`, `post_notice`), `core/hivewise_core/ingest.py`, `core/hivewise_core/sources.py`, `core/hivewise_core/feedback.py`, `core/hivewise_core/serving.py`, `core/hivewise_core/disputes.py`, `core/hivewise_core/questions.py` (`kb_ask`'s flagged branch)
- Test: `core/tests/test_erasure_person.py`

**Interfaces:**
- Consumes: Task 5's `PersonPlan`, `PersonErasure`, `resolve_person`, `union_plans`, `forget_person`; Task 4's `votes_of`, `delete_vote`, `delete_notices_to`, `delete_person`, `delete_key`; `Store.list_tokens(person_id)` (owned or bound), `Store.revoke_token(token_id, *, revoked_at, actor)`, `Store.list_votes(item_id)`, `Store.update_state(item_id, *, trust=..., actor)`, `Store.list_messages(*, recipient, states)`, `Store.list_source_states()`; `ingest_context.retire_message(store, message, *, now, actor) -> MessageState | None`; `trust.compute_trust(item, votes, *, authority)` with `context.source_authority`; `disputes.reroute_open_disputes(store, *, context, actor) -> list[Dispute]`; `questions.reroute_open_questions(store, *, context, actor) -> list[Item]` (each opens its own batches, so neither is called inside one); `errors.HivewiseError`, `StoreError`; `MessageKind.NOTICE`, `MessageKind.REVIEW_QUEUE`, `MessageKind.DISPUTE_THREAD` (`OutboxMessage.event`); `MessageState.PENDING`, `SENT`, `FAILED`; test helpers `make_token`, `make_key`, `agent_for`, `feedback.set_contested`, `hivewise_core.testing.sources.notify`, `owners.OwnersFile`, `OwnersEntry`. For the writes in flight (as built): `ingest._ingest_one`, `_ingest_question`, `_verify_and_authorise`, `_signature_problem(store, item, approver) -> str | None`, `_settle`, `_merge`, `_write_one`, `_reject(store, item, outcome, reason, *, actor, now) -> WriteResult`, `ingest(store, items, *, actor, context) -> list[WriteResult]`; `hivewise_core.testing.sources.opted_in(store, config=None)`, `source_config(name="standup", **overrides)`, `MODELS`; `ingest._verify_team_source` (step 1 of a team-source candidate: `source_not_opted_in` with no stored opt-in, `opt_in_not_current` against an empty `context.sources`); `ingest_context.is_team_source`, `is_kb_add`, `tombstoned`, `audit`, `post_notice(store, notice, *, graph, scope, actor) -> bool`; `Store.get_person`, `Store.get_token(token_id) -> TokenRecord | None`, Task 4's `is_erased`, `errors.ErasedPerson`; `disputes.open_or_join(store, a, b, *, context, actor) -> Dispute`, its `_route(store, *, topics, scope, context) -> Routing`, `disputes.rule(store, dispute_id, *, outcome, owner, claim=None, keep_id=None, context, blocklist, actor) -> RulingResult`, `RulingOutcome`; `matching.route_question(store, question, *, context) -> Routing`, `assign_expert(store, question, expert, *, context, actor, notify=True) -> Item`; `owners.Routing(owner, skipped)`, `ingest_context.audit_skipped`; `feedback.set_contested` (its owner notice goes through `post_notice`), `IngestContext.contested_threshold`; `questions.kb_ask(store, *, question, where, scope, topics, asker, reader, screen_completer, screen_budget, blocklist, context, actor, reviewer=None) -> AskResult`, its `matching.flagged_reviewer(store, question, *, context) -> Routing`; `models.FakeCompleter`, `Completion`, `Usage`, `data_payload`; `classify.ClassifyLabel.CONTRADICTS`; `hivewise_core.testing.questions.make_question`, `QUESTION_LINK`, `TEAM_PLATFORM`; `ScopeGraph.reader(person_id) -> Reader`; `sources._SourceHarvest._document`, `_queue`, `_put_candidates` (as built, `_queue(self, result) -> _Stop | None` and `_put_candidates(self, result) -> tuple[int, int, set[str]]`, called only by `_queue`, inside its batch, after `self._ready(self.store.list_persons())`), `SourceRun.ignored`, Task 4's `authored_by` and `normalised_names`, `Person.identities.speaker_names`, `connectors.Document`, `Segment` (`slack_user`), `factories.T0`, Task 5's `SPOKEN`, `harvest_source(store, config, connector, *, models, roles, pipeline, graph, now, ...)`; `feedback.kb_feedback(store, *, item_id, principal, value, note, reader, screen_completer, screen_budget, blocklist, context, actor) -> FeedbackResult`; `serving.kb_add(store, *, claim, kind, source_link, scope, author, screen_completer, screen_budget, blocklist, project) -> AddResult`; `models.OfflineCompleter`, `Completer`, `TokenBudget`, `classify.ClassifyRole`; test helpers `FakeConnector`, `meeting`, `opted_in`, `source_config`, `team_roles`, `MODELS` from `hivewise_core.testing.sources`, and `Scripted`, `question_context` from `.questions`.
- Produces:
  - `resolve_person` also fills `tokens = store.list_tokens(id)`; `votes = store.votes_of(principal_ids, person_id=id)` with `principal_ids` the person's id, `agent:<id>`, and `agent:<token id>` and `bot:<token id>` for each of those tokens; `sources_owned`, the names of `store.list_source_states()` whose `owner` or `delegate` is the person.
  - `forget_person`'s batch, step 4, after every item write so that nothing written during them survives:
    1. each vote of `plan.votes` still stored is `delete_vote`d; then each item that lost one and still has a row gets `update_state(trust=compute_trust(...))`. Its status is not changed: a contested item stays contested;
    2. each token not yet revoked is `revoke_token`ed at `context.now()`;
    3. `delete_notices_to(person_id)`, then each `NOTICE` or `REVIEW_QUEUE` message addressed to them, and each `DISPUTE_THREAD` message with `event == "ruled"` and `recipients == [person_id]`, in state `PENDING`, `SENT` or `FAILED` goes through `retire_message`;
    4. each key is `delete_key`ed; then `delete_person(person_id)`.
  - After the batch and the re-checks: `reroute_open_disputes` and `reroute_open_questions` in the context without the person; their ids fill `disputes_rerouted` and `questions_rerouted`. Each runs in its own `try` for `HivewiseError`: a failure is audited `reroute_deferred` (item id None, `related_id` the person's id, outside any batch) and sets `reroute_deferred = True`, so the erasure, which has committed, always returns its result.
  - `PersonErasure`'s eight later fields are filled: `keys` and `tokens` the ids, `votes` and `notices` counts, `retired` the message ids `retire_message` wrote, `sources_owned` the plan's.
  - The in-flight guard, in `hivewise_core.ingest_context` (not `erasure`, which imports `withdrawal`, which imports `ingest`: the guard there would be an import cycle):

    ```python
    def erased_person(store: Store, person_id: str | None) -> bool:
        """Whether `person_id` names a person `forget_person` erased and no one re-created:
        `store.is_erased(person_id)`, the set Task 4's guard reads. None is never erased. A
        re-created `[solo]` person, and every store that never erased anyone, pass."""
    ```
  - Each write batch below calls it before its write, so a write that read the person before the erasure and commits after it writes nothing of theirs, and degrades where the store would raise:
    - `sources._SourceHarvest._queue(self, result: DocumentResult, persons: Sequence[Person]) -> _Stop | None` and `_put_candidates(self, result: DocumentResult, persons: Sequence[Person]) -> tuple[int, int, int, set[str]]` (queued, skipped, erased, the hashes queued; widened from the built `_put_candidates(self, result) -> tuple[int, int, set[str]]`). `persons` is the `list_persons()` read `_document` passed to `run_team_document`, handed on by `_document` to `_queue` and by `_queue` to `_put_candidates`. A candidate is not put, and counts as erased, when its `author.person_id` is erased, or when it is unlinked and `authored_by(author, p.person_id, normalised_names(p.identities.speaker_names))` holds for some `p` of `persons` that `store.is_erased(p.person_id)` now holds for (read inside the batch). `_queue` unpacks the four and adds the erased count to `SourceRun.ignored` with the other counts, after the batch.
    - `ingest._in_flight_problem(store: Store, item: Item, context: IngestContext, *, signed: bool, queued: bool) -> str | None`: with `signed`, `_signature_problem(store, item, approver)` again (a key the erasure deleted answers `unknown_key`); then `"erased_person"` when `erased_person` holds for `item.core.author.person_id` or for the approver; then `"candidate_gone"` when `queued` and `store.get(item.core.id, INGEST_READER)` is None (an erasure, an opt-out or a reviewer discarded the candidate meanwhile); else None. `queued` is whether the item's own row was a `CANDIDATE` when the path's first batch read it: `_ingest_one` and `_ingest_question` read it first in that batch, before `_known`, and pass it to every call (a member push has no row on the server, so it is False). `_ingest_one` passes `signed` exactly when step 1 checked the signature (not `context.server_side`, not a team source, not a `kb_add` candidate) and calls it in its first batch after `_verify_and_authorise` passes and before `_settle`, first in its duplicate-merge batch (before `_merge`), and first in its last batch (before `_write_one`); `_ingest_question` passes `signed=False` and calls it in each of its two batches before the tombstone check. A reason is `_reject(store, item, WriteOutcome.REJECTED, reason, ...)`: audited `reject_<reason>` with the item id only, its candidate row discarded when there is one. Cost: an opt-out or a reviewer's discard racing an approved candidate now drops it too, as that discard intends.
    - `kb_feedback`'s batch, after its re-read: a principal whose `person_id` is erased, or whose id is `agent:<token id>` or `bot:<token id>` of a `store.get_token` record with `revoked_at` set, writes no vote. The batch is left with nothing written; then, outside any batch, `audit(action="refused_feedback", item_id=item_id, ...)` and `NotFound(item_id)`, as an unreadable item answers.
    - `serving.kb_add`: `put_candidate` runs in one `store.batch()` that first checks `erased_person(store, author.person_id)` and `tombstoned(store, item)` again; either answers `AddResult(id=None, outcome="blocked", flagged=False)` with nothing written. The docstring's "blocked by a tombstone" becomes "blocked by a tombstone or an erased author".
    - `ingest_context.post_notice`, the one notice writer, writes nothing and returns False when `erased_person(store, notice.recipient)`, checked after `can_read`. Every caller already handles False, the recipient-cannot-read answer. A raise there would roll back its caller's batch: an asker's question, a voter's vote, an ingest's dispute. Its docstring gains "or is erased".
    - **Routed past an erased owner, in the batch.** `route` and `route_question` make no model call and write nothing, so both write paths that store a routed owner route again inside their batch. In `disputes.open_or_join`'s new-dispute branch, while `erased_person(store, routing.owner)` holds, `context = dataclasses.replace(context, graph=context.graph.without(routing.owner))` and `routing = _route(...)` again. Each pass removes one person, so it ends. The dispute opens with that owner, which may be None, and `audit_skipped` audits the final routing. `_ingest_question`'s second batch does the same with `route_question` before `assign_expert`, so the question goes to that expert, which may be None. `questions.kb_ask`'s flagged branch, when `reviewer is None`, moves its `flagged_reviewer(store, item, context=context)` call inside its batch and does the same: while `erased_person(store, routing.owner)` holds, it routes again with `dataclasses.replace(context, graph=context.graph.without(routing.owner))`; `audit_skipped` audits the final routing and `put_candidate` stores that expert, which may be None. A given `reviewer` is not routed again. A question or dispute left with no owner waits for the existing `reroute_open_questions` and `reroute_open_disputes`. `assign_expert` and `set_contested` are unchanged: an erased expert passed to `assign_expert` by any other caller is refused by the store.
    - No new audit action but `reject_erased_person` and `reject_candidate_gone`, and no pinned list holds the `reject_` reasons.
  - In `hivewise_core.testing.erasure`: `ErasingCompleter(inner: Completer, erase: Callable[[], object])`, whose `model_id` is `inner`'s; its first `complete_json` calls `erase()` once, then every call answers from `inner`. It runs `forget_person` between a path's first read and its write, outside any batch, as a model call is. `Contradicting()`, a classify completer (`model_id = "erasure-contradicting"`) that answers every `Classification` with `{"label": "contradicts"}` and every `QuestionMatch` with `{"answers": False, "confidence": 0.0}`, each with `Usage()`.

- [ ] **Step 1: Write the failing tests**

```python
# core/tests/test_erasure_person.py
def test_the_person_record_keys_and_tokens_go(store, clock):
    # p3 has two keys, a person token and a bot token they own; p1 has a key and a token
    # after: get_person("p3") is None; list_keys("p3") == []; each of p3's tokens has revoked_at == clock.now
    # p1's key and token are untouched; done.keys and done.tokens hold p3's ids

def test_their_votes_go_and_trust_is_recomputed(store, clock):
    # on alice's item: "wrong" votes by Principal p3 human, agent_for("p3"), agent:<p3's token>, bot:<p3's bot>,
    # and bob's; the item set contested first. After: list_votes == [bob's];
    # trust == compute_trust(item, [bob's], authority=context.source_authority)
    # the item is still CONTESTED; done.votes == 4

def test_notices_and_direct_messages_to_them_go(store, clock):
    # notices to p3 (one dismissed) and one to p1; a SENT NOTICE message to p3, a never-attempted PENDING one,
    # a SENT DISPUTE_THREAD "ruled" message to p3 alone, and a SENT one to p1. After: list_notices("p3",
    # include_dismissed=True) == []; p3's messages are RECALL, CANCELLED and RECALL; p1's notice and message are
    # unchanged; done.notices == 2; done.retired holds the three ids

def test_questions_and_disputes_they_held_are_rerouted(store, clock):
    # a fifth person p5 in team:platform; owners list [p3, p5] for "deploys"
    # an open question alice asked, assigned to p3; an open platform dispute owned by p3
    # after: the question's assigned_expert == "p5" and the dispute's owner == "p5"; both ids are in the result

def test_a_failed_reroute_still_returns_the_erasure(store, clock, monkeypatch):
    # the setup of test_questions_and_disputes_they_held_are_rerouted, then
    # monkeypatch erasure.reroute_open_disputes to raise StoreError("x"): forget_person returns;
    # done.reroute_deferred is True; get_person("p3") is None; the audit holds ("reroute_deferred", None, "p3");
    # questions are still rerouted (done.questions_rerouted holds the question's id)

def test_sources_they_own_are_listed_and_left(store, clock):
    # a SourceState owned by p3: done.sources_owned == ["standup"]; the stored state is equal to before

@pytest.mark.parametrize("raising", ["delete_person", "revoke_token"])
def test_a_failure_inside_the_batch_leaves_everything(store, clock, monkeypatch, raising):     # Review Focus 3
    # p3 holds two items, a key and an unrevoked token (so revoke_token is reached)
    # snapshot(store): each p3 item's id and status, get_person, list_keys, each token's revoked_at, list_votes,
    #   list_notices, and blocked(...) of each claim
    monkeypatch.setattr(store, raising, raises_runtime_error)
    with pytest.raises(RuntimeError):
        forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert snapshot(store) == before
    monkeypatch.undo()
    forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert store.get_person("p3") is None

def test_a_second_run_finds_no_one(store, clock):
    forget_person(store, "p3", runner="p3", context=context(store, clock), actor="p3")
    for runner in ("p0", "p3"):
        with pytest.raises(NotFound):
            forget_person(store, "p3", runner=runner, context=context(store, clock), actor=runner)

def test_the_audit_log_holds_ids_only(store, clock):
    # after an erasure of a person with items, merged entries and a speaker name:
    texts = [f for e in store.query_audit() for f in (e.actor, e.action, e.item_id or "", e.related_id or "", e.on_behalf_of or "")]
    leaked = any(word in text for text in texts for word in ("Carol", "carol c.", "platform claim", "session://"))
    assert not leaked

# --- writes in flight (Review Focus 1); erase = lambda: forget_person(store, "p3", runner="p0",
#     context=context(store, clock), actor="p0"); each hook runs it once, between the path's first read and its write

def test_erased_person_reads_the_erased_set(store, clock):
    assert not erased_person(store, "p3") and not erased_person(store, None) and not erased_person(store, "ghost")
    forget_person(store, "p3", runner="p0", context=context(store, clock), actor="p0")
    assert erased_person(store, "p3")
    store.put_person(Person(person_id="p3", display_name="Carol", teams=["platform"], org="acme"), actor="seed",
                     recreate=True)
    assert not erased_person(store, "p3")                      # re-created under the same id

@pytest.mark.parametrize("kind", ["meeting", "slack"])
def test_a_harvest_that_read_them_before_the_erasure_queues_nothing_of_theirs(store, clock, kind):
    # "standup" opted in as test_team_harvest.py does (opted_in, source_config); harvest_source(...,
    # roles=team_roles(extract=ErasingCompleter(OfflineCompleter(), erase)))
    # "meeting": FakeConnector([meeting(("Carol C.", "The deploy window is Tuesday."))]): linked to p3 by speaker name
    # "slack": FakeConnector([Document(connector="fake", link="slack://C1/2026-10-01", kind="slack", text="",
    #   segments=[Segment(speaker="Carol C.", text="The deploy window is Tuesday.", slack_user="U0CAROL")],
    #   captured_at=T0)]): p3 links no Slack id, so the candidate's author is unlinked "Carol C."
    # after: run.queued == 0 and run.ignored == 1; store.list_candidates(None, harvester_ids=["source:standup"]) == []
    assert store.items_of_person("p3", names=["Carol C."]) == []

@pytest.mark.parametrize("path, reason", [
    ("member_push", "unknown_key"),       # signed by p3's key, context server_side=False; p3 author and approver
    ("team_source", "erased_person"),     # a "standup" candidate authored CAROL, approved by its owner p1
    ("duplicate", "erased_person"),       # the team-source candidate, Scripted(duplicates=...) of ALICE's neighbour
    ("question", "erased_person"),        # a flagged question p3 asked, assigned_expert p1, approved by p1
    ("team_source_by_name", "candidate_gone"),   # a put "standup" candidate authored SPOKEN, approved by p1
    ("duplicate_by_name", "candidate_gone"),     # that SPOKEN candidate, Scripted(duplicates=...) of ALICE's neighbour
])
def test_an_ingest_that_passed_step_1_before_the_erasure_writes_nothing_of_theirs(store, clock, path, reason):
    # a live ALICE neighbour in team:platform (for "question", an open question ALICE asked there), so the classify
    # role is called between the batches; the ingest context is
    # question_context(clock, graph=graph_of(store), classifier=ClassifyRole(ErasingCompleter(Scripted(...), erase),
    # TokenBudget("classify", None))), built before the erasure (p3 still in its graph)
    # the four team-source cases ("team_source", "duplicate", "team_source_by_name", "duplicate_by_name") also call
    # opted_in(store) before the candidate is put, and add sources=[source_config()], models=MODELS to that context
    # (as core/tests/test_sources.py::context does), so _verify_team_source passes step 1 and classify runs;
    # "member_push" and "question" stay as written
    # [result] = ingest(store, [item], actor="t", context=ctx)
    # result.outcome is WriteOutcome.REJECTED and result.reason == reason
    # store.items_of_person("p3", names=["Carol C."]) == [] and
    # store.merged_sources_of_person("p3", names=["Carol C."]) == []
    # no item's corroborated_by names p3; the audit holds (f"reject_{reason}", item id, None)

@pytest.mark.parametrize("principal", ["human", "bot"])   # Principal p3 human; Principal("bot:<p3's bot token>", None, "agent")
def test_a_vote_screened_before_the_erasure_is_not_recorded(store, clock, principal):
    # alice's live platform item; kb_feedback(..., note="Looks stale.", screen_completer=ErasingCompleter(OfflineCompleter(), erase))
    # raises NotFound; list_votes(item) holds no vote of that principal; the last audit row is ("refused_feedback", item id)

def test_a_kb_add_screened_before_the_erasure_queues_nothing(store, clock):
    # kb_add(..., author=CAROL, screen_completer=ErasingCompleter(OfflineCompleter(), erase))
    # == AddResult(id=None, outcome="blocked", flagged=False)
    assert store.items_of_person("p3") == []

# the round-10 paths (ruling R10-1): p5 in team:platform (put_person before the context is built), and
# owners = OwnersFile(entries=[OwnersEntry(topic="deploys", experts=["p3", "p5"])]); every item has topics ["deploys"];
# these tests' hook is erase = lambda: forget_person(store, "p3", runner="p0", context=context(store, clock,
#   owners=owners), actor="p0"), so the erasure's own post-batch reroutes read the same owners file (p3, then p5)

@pytest.mark.parametrize("path", ["question", "dispute"])
def test_a_question_or_dispute_routed_before_the_erasure_names_someone_else(store, clock, path):
    # "question": an earlier open ALICE question in team:platform (so the duplicate check calls classify), then
    #   make_question("Who owns the deploy freeze?", asker=ALICE), ingested with question_context(clock,
    #   graph=graph_of(store), owners=owners, classifier=ClassifyRole(ErasingCompleter(Scripted(), erase), ...))
    # "dispute": a live ALICE item in team:platform, then a newer ALICE item ingested with the classifier
    #   ClassifyRole(ErasingCompleter(Contradicting(), erase), ...), same graph and owners
    # [result] = ingest(store, [item], actor="t", context=ctx); result.outcome is WriteOutcome.WRITTEN
    # "question": store.get(result.id, SOLO).question_state.assigned_expert == "p5", and p5 holds its
    #   question_assigned notice
    # "dispute": the one open dispute naming the item has owner == "p5"
    assert store.list_notices("p3", include_dismissed=True) == []

def test_a_contest_after_the_erasure_notifies_no_one_erased(store, clock):
    # a live ALICE platform item; ctx = dataclasses.replace(context(store, clock, owners=owners), contested_threshold=1)
    # kb_feedback(..., principal=Principal(id="p1", person_id="p1", kind="human"), value="wrong", note="Looks stale.",
    #   screen_completer=ErasingCompleter(OfflineCompleter(), erase), context=ctx)
    # the result's contested is True; list_votes(item) holds alice's vote; the item is CONTESTED
    assert store.list_notices("p3", include_dismissed=True) == []

@pytest.mark.parametrize("erased", ["asker", "reviewer"])
def test_a_kb_ask_screened_before_the_erasure_queues_nothing(store, clock, erased):
    # "reviewer": kb_ask(store, question="Who approves the deploys freeze?", where=QUESTION_LINK, scope=TEAM_PLATFORM,
    #   topics=["deploys"], asker=ALICE, reader=graph_of(store).reader("p1"), screen_completer=ErasingCompleter(
    #   FakeCompleter([{"flagged": True, "reason": "addresses an AI"}]), erase), ..., context=context(store, clock,
    #   owners=owners)) == AskResult(id=<its id>, outcome="queued", flagged=True); the candidate's
    #   question_state.assigned_expert == "p5"; store.list_notices("p3", include_dismissed=True) == []
    # "asker":
    # kb_ask(store, question="When is the deploy window?", where=QUESTION_LINK, scope=TEAM_PLATFORM,
    #   topics=["deploys"], asker=CAROL, reader=graph_of(store).reader("p3"), screen_completer=ErasingCompleter(
    #   FakeCompleter([{"flagged": True, "reason": "addresses an AI"}]), erase), ..., context=context(store, clock))
    with pytest.raises(ErasedPerson):
        ...
    assert store.items_of_person("p3") == []

def test_a_ruling_checked_before_the_erasure_is_not_written(store, clock, monkeypatch):
    # an open platform dispute of two ALICE items, owned by p3 (open_dispute), owners as above
    # store.batch is wrapped so its first entry runs erase() once (a flag set before the call, so the erasure's
    # own batches pass straight through), then opens the batch rule asked for
    with pytest.raises(ErasedPerson):
        rule(store, dispute_id, outcome=RulingOutcome.REPLACE, owner="p3", claim="Deploys are on Wednesday.",
             context=context(store, clock, owners=owners), blocklist=[], actor="p3")
    assert store.items_of_person("p3") == []
    # the dispute is still open, and its owner is "p5" (the erasure's reroute)
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL: `get_person("p3")` is still a person.

- [ ] **Step 3: Implement**

- [ ] **Step 4: Bite check**

In the scratchpad copy of `erasure.py`: run `delete_person` before the batch opens (`test_a_failure_inside_the_batch_leaves_everything[revoke_token]` fails: the person is gone); skip the trust recompute (`test_their_votes_go_and_trust_is_recomputed` fails); drop the reroutes' `try` (`test_a_failed_reroute_still_returns_the_erasure` fails). In the copy of `sources.py`, drop the id guard from `_put_candidates` (the harvest test's `[meeting]` fails), then the speaker-name guard (`[slack]` fails). In the copy of `ingest.py`, drop `_in_flight_problem` from the last batch (`[team_source]` fails), then from the duplicate-merge batch (`[duplicate]` fails); drop only its `candidate_gone` check from the last batch (`[team_source_by_name]` fails), then from the duplicate-merge batch (`[duplicate_by_name]` fails). In the copy of `feedback.py`, drop the token check (`[bot]` fails). In the copy of `serving.py`, put the candidate outside the new batch's guard (the `kb_add` test fails). In the copy of `ingest_context.py`, drop `post_notice`'s erased check (`test_a_contest_after_the_erasure_notifies_no_one_erased` fails: the store refuses the notice, and the vote's batch rolls back). In the copy of `disputes.py`, drop the reroute from `open_or_join` (`[dispute]` fails with `ErasedPerson`). In the copy of `ingest.py`, drop the reroute from `_ingest_question` (`[question]` fails). In the copy of `questions.py`, leave `flagged_reviewer` before the batch with no reroute (`test_a_kb_ask_screened_before_the_erasure_queues_nothing[reviewer]` fails with `ErasedPerson`).

- [ ] **Step 5: Run the PASS gate**

- [ ] **Step 6: Commit**

```bash
git add core
git commit -m "feat(erasure): forget_person removes the person's record, keys, tokens, votes and notices, and no write in flight brings them back or routes to them"
```

### Task 7: The erasure report, and reading its messages again later

Spec: `forget` and `forget_person` "erase and return an erasure report"; the report shows text only for scopes its runner reads; co-contributors, undeletable messages and session-browser facets are listed in it; `--everyone`'s report says the claim is blocked for everyone.

**Files:**
- Modify: `core/hivewise_core/wire.py`, `core/hivewise_core/erasure.py`
- Test: `core/tests/test_erasure_report.py` (new)

**Interfaces:**
- Consumes: Tasks 5 and 6's `authorise_person_erasure`, `resolve_person`, `forget_person`, `PersonPlan`, `PersonErasure`; `withdrawal.forget_item(store, item_id, *, person_id, everyone, context, actor) -> tuple[ErasureReport, WithdrawalReport]`; `withdrawal._refuse`; `withdrawal.reapprove(store, item_id, *, person_id, context, actor)` (a test helper here); `wire.WithdrawalSummary`; `Store.get(item_id, reader)`, `Store.merged_entry(item_id) -> tuple[str, MergedSource] | None`, `Store.list_messages(*, names_item=None, recipient=None, ...)`, `Store.query_audit(*, item_id=None)`, `Store.list_persons()`; `store.Reader.can_read(scope)`; `sanitize.one_line_safe(text, *, limit=None) -> str`; `privacy.pipeline.SESSION_SOURCE`, `MEMORY_SOURCE`, `TEAM_SOURCE_TYPES`; `records.MessageKind`, `MessageState`; `schema.Status`, `Item`, `Source`, `LinkType`; `Store.link(from_id, type, to_id, *, actor)` (the admin test's setup); `serving.CitationSource` (`type`, `link`, `excerpt`, `captured_at`); `store.in_message_order(messages)`; `ingest_context.is_team_source(item) -> bool`; `sources.sources_reviewed_by(store, person_id, *, configs, graph) -> list[SourceState]`, `sources.reviews_candidate(item, states) -> bool`; `IngestContext.sources`; test helpers `hivewise_core.testing.sources.source_config(name="standup", **overrides)` (owner p1, delegate p3) and `opted_in(store, config)`.
- Produces, in `hivewise_core.wire`:

  ```python
  # What each surface of the spec's Erasure table is, after an erasure. M5b adds two.
  ERASURE_SURFACES: dict[str, str] = {
      "store_rows_and_indexes": "removed",
      "audit_log": "kept_ids_only",
      "notifier_messages": "see_messages",
      "slack_replies": "see_messages",
      "member_copies": "removed_on_next_sync",
      "erased_persons_machines": "kept_until_deleted_there",
      "sources_not_owned": "listed",
      "needs_review_and_cursors": "not_searched",
      "model_providers": "out_of_reach",
      "copies_taken_elsewhere": "out_of_reach",
  }

  class ErasedItemView(BaseModel):
      """One row, merged entry or queue row an erasure removed, as its runner may see it.
      `shown` False means id and counts only: `how` is "erased", `scope`, `claim` and
      `merged_into` are None and `sources` and `co_contributors` empty. Every text is one
      safe line."""
      item_id: str
      how: Literal["forgotten", "merged_entry", "declined", "discarded", "erased"]
      shown: bool
      scope: str | None = None
      claim: str | None = None
      merged_into: str | None = None
      sources: list[CitationSource] = []
      co_contributors: list[str] = []      # display names
      co_contributor_count: int = 0

  class MessageLine(BaseModel):
      """One outbox row that carried an erased item or was addressed to an erased person:
      ids, a state and fixed words only. `pending` is a RECALL row the worker has yet to
      delete; `ref` is set only for an UNDELETABLE row that has one, to delete by hand, and
      only when the row's `named_scopes` is neither None nor empty and the runner's reader
      reads every scope in it (rulings R3-1 and R4-1); otherwise None, for an admin too."""
      id: str
      kind: MessageKind
      state: MessageState
      pending: bool
      transport: str | None
      ref: str | None
      error: str | None

  class PersonRecordsView(BaseModel):
      """A person's erasure beyond their items: counts, and ids the runner reads.
      `rechecked` and `deferred` count only ids the runner reads, as `withdrawal_summary`
      does; `questions_rerouted` counts only questions `store.get(id, reader)` returns, and
      `disputes_rerouted` only disputes whose `get_dispute(id).scope` the reader reads."""
      tombstones: int
      restored: list[str]
      rechecked: int
      deferred: int
      notified: int
      keys: int
      tokens: int
      votes: int
      notices: int
      questions_rerouted: int
      disputes_rerouted: int
      sources_owned: list[str]
      reroute_deferred: bool

  class ErasureReportView(BaseModel):
      command: Literal["forget", "forget_everyone", "forget_person"]
      subject: str                              # the item id, or the person id
      summary: WithdrawalSummary | None         # an item's forget; None for a person's
      person: PersonRecordsView | None          # a person's; None for an item's
      items: list[ErasedItemView]
      messages: list[MessageLine]
      not_owned: list[str]                      # source links of shown items, each one safe line
      not_owned_hidden: int                     # such sources on items not shown
      surfaces: dict[str, str]                  # ERASURE_SURFACES
  ```
- Produces, in `hivewise_core.erasure`:

  ```python
  def readable_ids(store: Store, ids: Sequence[str], reader: Reader) -> list[str]: ...
  def merge_target(store: Store, item_id: str, reader: Reader) -> tuple[bool, str | None]: ...
  def withdrawal_summary(
      store: Store, report: WithdrawalReport, *, reader: Reader,
      merge: tuple[bool, str | None], tombstones: int, unlinked: int,
  ) -> WithdrawalSummary: ...
  def item_view(
      item: Item, *, how: Literal["forgotten", "declined", "discarded"], readable: bool,
      own_queue: bool, persons: Mapping[str, Person],
  ) -> ErasedItemView: ...
  def entry_view(target: Item, entries: Sequence[MergedSource], *, readable: bool) -> ErasedItemView: ...
  def in_own_queue(store: Store, item: Item, *, runner: str, context: IngestContext) -> bool: ...
  def message_lines(
      store: Store, *, reader: Reader, item_ids: Sequence[str] = (),
      recipient: str | None = None,
  ) -> list[MessageLine]: ...
  def forget_reported(
      store: Store, item_id: str, *, person_id: str, everyone: bool, reader: Reader,
      context: IngestContext, actor: str,
  ) -> ErasureReportView: ...
  def forget_person_reported(
      store: Store, person_id: str, *, runner: str, reader: Reader,
      context: IngestContext, actor: str,
  ) -> ErasureReportView: ...
  def erasure_status(
      store: Store, *, item_ids: Sequence[str] = (), recipient: str | None = None,
      person_id: str, reader: Reader, context: IngestContext, actor: str,
  ) -> list[MessageLine]: ...
  ```
  - `merge_target` and `withdrawal_summary` are `routes/items.py`'s `_merge_target` and `_summary`, moved here unchanged in rule and taking a `Reader`: (merged, merged_into only when the reader reads the target); `restored` lists, and `rechecked` and `deferred` count, only ids the reader reads. `readable_ids` is the one filter for that: the ids, in order, whose `store.get(id, reader)` is not None (`_summary`'s inner `readable`, hoisted). `withdrawal_summary` and `forget_person_reported`'s `PersonRecordsView` (`restored`, `rechecked`, `deferred`, `questions_rerouted`) both call it and filter by no other means.
  - `readable` is decided by the store, never in Python: `forget_reported` and `forget_person_reported` pass `store.get(item id, reader) is not None` for an item, and the same read of the target for an entry, each made before the erasure, as `merge_target` and `compromise_key` decide (so the store's scope filter, and RLS on Postgres, decide what a report shows).
  - `in_own_queue`: whether the row sits in the runner's own review queue, read before the erasure in the context as given. For a team-source row (`is_team_source(item)`), `reviews_candidate(item, sources_reviewed_by(store, runner, configs=context.sources, graph=context.graph))`: it sits in its source's reviewers' queue, never in its speaker's, whoever its `author` names. For any other row, `item.core.author.person_id == runner`.
  - `item_view`: `shown` is `readable`, and for a `CANDIDATE` or `EXPIRED` row also `own_queue`. Not shown, its `how` is `"erased"` whatever was done, since `discarded` and `declined` would tell a non-reader the row's status. Shown, it carries the scope, the claim, the item's own sources, and the display names of its merged entries' authors and of each corroborator who has no entry and is in `persons`, each once, in order. `co_contributor_count` is the number of distinct contributors, shown or not. Both leave out the item's own author, as `_co_contributor_notices` does (a self-restatement is no co-contribution): an entry or corroborator whose `person_id` is `item.core.author.person_id` when that is set, and an unlinked entry whose `normalise_claim(display_name)` equals that of the item's author. `entry_view`: one view per merged item id, `entries` being that target's entries with that `item_id`; `how="merged_entry"` (`"erased"` when not shown), `item_id` theirs; shown when `readable` (the target's read), with the scope, each entry's own source in order, `merged_into` the target id and no claim. `forget_reported` on a merged id passes every entry of the target with that id.
  - `message_lines`: every message naming one of `item_ids` (`names_item`), and every one addressed to `recipient`, each once, in `in_message_order`. `transport` is the text of `transport_ref` before its first `:` when the ref holds one, and None otherwise (no ref, or a bare ref such as `FakeTransport`'s `fake-1`). `ref` follows `MessageLine`'s rule, `bool(named_scopes) and all(reader.can_read(scope) for scope in named_scopes)`, so an empty record shows it to no one: the record was written while the items existed, and by now they may not. `forget_reported` and `forget_person_reported` pass their `reader`, and `erasure_status` its own.
  - `forget_reported`: reads the item, or its merged entry and target, and the stored persons; builds the view; calls `forget_item` (whose authority check, audit and errors stand, so nothing is returned to a refused runner); then assembles the report. `command` is `forget_everyone` when `everyone`. `own_queue` is `in_own_queue(store, item, runner=person_id, context=context)`.
  - `forget_person_reported`: `authorise_person_erasure`, `resolve_person`, the views of every `authored` item (`discarded` for a candidate or expired row, with `own_queue = in_own_queue(store, item, runner=runner, context=context)`), every `merged` and every `merged_on_authored` group, by (target id, merged item id) as Task 5 groups them (`entry_view`) and every `held_signed` item (`declined`), then `forget_person(..., plan=plan)`, then it keeps only the pre-batch views the result names: an item view whose `how` is `forgotten`, `discarded` or `declined` when the result's list of that name holds its id, and an entry view when its (target id, merged item id) pair is in `unmerged` or `merged_forgotten`. Every other pre-batch view is dropped (a row already gone, an entry already removed, a held item re-approved meanwhile). Then one view per id in the result's `found_in_batch`, and per id the result erased under another list than its view's, id and counts only (`shown` False, `how` `"erased"`, `co_contributor_count` 0), then the report: `messages = message_lines(reader=reader, item_ids=<every erased id>, recipient=person_id)`. `report.items` holds the shown views in the order above, then every hidden view sorted by `item_id`, so a hidden view's place tells no one whether it was an authored row, a merged entry or a declined item; `_report_lines` prints them in that order.
  - `not_owned`: the links of sources of type `SESSION_SOURCE`, `MEMORY_SOURCE` or one of `TEAM_SOURCE_TYPES` on shown views, each once; `not_owned_hidden` counts them on views not shown.
  - `erasure_status`: for `item_ids`, the runner must be an admin of `context.graph`, or, for every id, the `actor` or `on_behalf_of` of an audit row of that id whose action is one of `forget`, `forget_merged`, `retract`, `retract_merged`, `delete_item`, `discard_candidate`. For `recipient`, an admin only. Anyone else gets `NotAuthorised`, audited `refused_erasure_status` with no item id, outside any batch. It returns `message_lines(store, reader=reader, ...)`.

- [ ] **Step 1: Write the failing tests**

```python
# core/tests/test_erasure_report.py — fixtures as test_erasure_person.py's; helpers imported from
# hivewise_core.testing.erasure; plus
# seeded(store, clock) = hivewise_core.testing.scope_leaks.seed_team(store, clock)

def test_a_readable_forget_shows_the_claim_sources_and_names(store, clock):
    # alice forgets her platform item, which holds a merged entry by CAROL and a corroboration by p3, and alice's own
    # restatement (a merged entry by ALICE, corroborator None), which names no co-contributor
    # report.command == "forget"; report.summary == the WithdrawalSummary the route answered before
    # [view] = report.items; view.shown; view.claim == the claim; view.scope == "team:platform"
    # view.sources[0].link == "session://1"; view.co_contributors == ["Carol"]; view.co_contributor_count == 1
    # report.not_owned == ["session://1"]; report.not_owned_hidden == 0; report.surfaces == ERASURE_SURFACES

def test_an_unreadable_item_is_an_id_and_counts(store, clock):                 # Review Focus 4
    seeded = seed_team(store, clock)
    daves = seeded.members["platform"][1]                   # dave wrote it; he reads no team
    report = forget_person_reported(store, "p4", runner="p4", reader=team_graph().reader("p4"),
                                    context=context(store, clock), actor="p4")
    [view] = [v for v in report.items if v.item_id == daves.core.id]
    assert (view.shown, view.how, view.scope, view.claim, view.sources, view.co_contributors) == (
        False, "erased", None, None, [], [])
    dumped = report.model_dump_json()
    leaked = any(text in dumped for text in ("Thursday", "team:platform", "session://", "Alice"))
    assert not leaked
    assert report.not_owned == [] and report.not_owned_hidden == 1

def test_an_admin_outside_every_scope_sees_ids_only(store, clock, monkeypatch):
    # seeded; then store.link(members["platform"][0].core.id, LinkType.RELATED, members["platform"][1].core.id,
    # actor="t"), so alice's erasure re-checks dave's live platform item
    # a spy on erasure.forget_person (monkeypatch, calling through) keeps its PersonErasure as `done`
    # root (p0, reader team_graph().reader("p0")) erases alice: every view has shown False; the dump holds none of
    # alice's claims, scopes or links
    # assert done.rechecked == [members["platform"][1].core.id]     # the unfiltered result re-checked it
    # assert report.person.rechecked == 0                           # the view counts none root cannot read
    # assert [v.item_id for v in report.items] == sorted(v.item_id for v in report.items)   # hidden views by id only

@pytest.mark.parametrize(("runner", "shown"), [("p3", True), ("p6", False)])
def test_a_queue_row_is_shown_only_to_its_own_person(store, clock, runner, shown):
    # each case on its own store. p6 = Person(person_id="p6", display_name="Fran", teams=["platform"], org="acme",
    # admin=True), stored before context(store, clock) is built; carol's candidate in team:platform (author CAROL)
    # report = forget_person_reported(store, "p3", runner=runner, reader=graph_of(store).reader(runner), ...)
    # the candidate's view: view.shown == shown; shown, view.claim is its claim; not shown, how == "erased"

@pytest.mark.parametrize(("delegate", "shown"), [(None, False), ("p3", True)])
def test_a_team_source_candidate_is_shown_only_to_its_reviewers(store, clock, delegate, shown):
    # config = source_config(delegate=delegate) (owner p1); opted_in(store, config);
    # ctx = dataclasses.replace(context(store, clock), sources=[config]); a CANDIDATE in team:platform authored
    # Author(person_id="p3", display_name="Carol", harvester_id="source:standup"), so it is carol's (the spec's
    # "authored") but sits in the source's reviewers' queue
    # report = forget_person_reported(store, "p3", runner="p3", reader=graph_of(store).reader("p3"), context=ctx, ...)
    # the candidate's view: view.shown == shown; not shown, how == "erased" and its claim is not in
    # report.model_dump_json() (a boolean computed first)

def test_everyone_is_named_in_the_report(store, clock):
    # an eligible listed expert forgets with everyone=True: report.command == "forget_everyone"

def test_a_merged_id_reports_its_entry(store, clock):
    # forget_reported on a merged id: one "merged_entry" view, merged_into the target for a reader of it,
    # None and shown False for the entry's author once they left the scope; summary.merged is True

def test_messages_are_listed_by_state(store, clock):
    # the item was carried by a SENT notice message (ref "fake-1"), a never-attempted PENDING one, and a kept
    # Slack reply. Right after forget_reported: states RECALL (pending True), CANCELLED, RECALL (pending True)
    # after recall_due with `transport = FakeTransport(); transport.undeletable = True`: message_lines, with a reader of the item's scope, shows the notice UNDELETABLE with
    # ref "fake-1" and transport None (a bare ref), and the kept reply UNDELETABLE with transport "slack";
    # a row whose delete raised TransportError stays pending with its error word

@pytest.mark.parametrize(("runner", "shown"), [("p0", False), ("p1", True)])
def test_a_ref_is_shown_only_to_a_reader_of_every_scope_it_named(store, clock, runner, shown):   # ruling R3-1
    # alice's platform item, cited by a kept reply "C0PLATFORM:1700000000.000100"; alice retracts it, then
    # recall_due with `transport = FakeTransport(); transport.undeletable = True` leaves the APP_REPLY row
    # UNDELETABLE with named_scopes == ["team:platform"]. `runner` (root, who reads no scope, or alice) forgets it:
    # reader = team_graph().reader(runner)
    # report = forget_reported(store, item id, person_id=runner, everyone=False, reader=reader, ...)
    # [line] = [m for m in report.messages if m.kind is MessageKind.APP_REPLY]
    # (line.ref == "slack:C0PLATFORM:1700000000.000100") is shown, and line.ref is None when not shown
    # the same for erasure_status(item_ids=[item id], person_id=runner, reader=reader, ...)
    # leaked = "C0PLATFORM" in report.model_dump_json(); assert leaked is shown

def test_a_reply_citing_an_unread_scope_shows_no_ref(store, clock):   # ruling R3-1
    # carol's platform item and alice's person:p1 item, both cited by the kept reply "D0ALICE:1700000001.000200";
    # carol retracts hers; recall_due with an undeletable FakeTransport leaves the APP_REPLY row UNDELETABLE with
    # named_scopes == ["person:p1", "team:platform"]; carol (reads team:platform, not person:p1) forgets it with
    # reader team_graph().reader("p3"): the APP_REPLY line's ref is None, and so is erasure_status's for her;
    # leaked = "D0ALICE" in report.model_dump_json(); assert not leaked

@pytest.mark.parametrize(("runner", "shown"), [("p0", False), ("p1", True)])
def test_a_dispute_threads_ref_is_shown_only_to_a_reader_of_its_dispute(store, clock, runner, shown):   # ruling R4-1
    # a platform dispute (make_dispute(scope="team:platform"), open_dispute) and a SENT DISPUTE_THREAD "ruled" message
    # to p3 alone, transport_ref "fake-thread"; forget_person_reported(store, "p3", runner="p0", ...) retires it
    # (step 4.3); recall_due with `transport = FakeTransport(); transport.undeletable = True` leaves it UNDELETABLE
    # [line] = message_lines(store, reader=team_graph().reader(runner), recipient="p3")
    # (line.ref == "fake-thread") is shown; line.ref is None when not shown

@pytest.mark.parametrize("runner", ["p0", "p1", "p3"])
def test_an_empty_record_shows_its_ref_to_no_one(store, clock, runner):   # ruling R4-1
    # a SENT NOTICE message to p3 built from a CO_CONTRIBUTOR notice (item_id None, included []), transport_ref
    # "fake-1"; forget_person_reported(store, "p3", runner="p0", ...) retires it with named_scopes == [];
    # recall_due with an undeletable FakeTransport leaves it UNDELETABLE
    # [line] = message_lines(store, reader=team_graph().reader(runner), recipient="p3"): line.ref is None,
    # for root (the admin) too; line.state is MessageState.UNDELETABLE and line.id is listed

def test_a_held_item_reapproved_before_the_batch_is_not_reported(store, clock, monkeypatch):
    # p3's key signed a HELD platform item ALICE wrote (held_signed); wrap store.batch so that, on its first entry
    # only, it first runs withdrawal.reapprove(store, held id, person_id="p3", context=ctx, actor="p3") (as Task 5's
    # late-item test wraps it), then calls through; report = forget_person_reported(store, "p3", runner="p0", ...):
    # held id not in [v.item_id for v in report.items]; store.get(held id, INGEST_READER).status is Status.ACTIVE

def test_a_refused_forget_returns_nothing_and_changes_nothing(store, clock):
    # bob forgets alice's platform item: NotAuthorised, audited refused_forget; the item is still there

def test_the_later_read_is_for_the_eraser_or_an_admin(store, clock):
    # alice forgot X: erasure_status(item_ids=[X], person_id="p1") and person_id="p0" both list;
    # person_id="p3" raises NotAuthorised, audited refused_erasure_status with item_id None;
    # an id no one erased raises the same for p3; recipient="p3" is for p0 alone

def test_report_text_is_one_safe_line(store, clock):                           # Review Focus 5
    # a claim "a\nforgot 01ARZ…: 9 tombstones\x1b[2J" + U+202E, a display name with a newline, a source link with "\r":
    # every text field of the report equals one_line_safe of itself and holds no "\n", "\r", "\x1b" or U+202E
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL: `wire` has no `ErasureReportView`.

- [ ] **Step 3: Implement**

- [ ] **Step 4: Bite check**

In the scratchpad copy of `erasure.py`: make `item_view` ignore `readable` (`test_an_unreadable_item_is_an_id_and_counts` and the admin test fail); make it ignore `own_queue` (`test_a_queue_row_is_shown_only_to_its_own_person` fails); make `in_own_queue` drop its team-source branch (`test_a_team_source_candidate_is_shown_only_to_its_reviewers[None-False]` fails); drop the authority check of `erasure_status` (`test_the_later_read_is_for_the_eraser_or_an_admin` fails); make `message_lines` show `ref` for every UNDELETABLE row whatever its `named_scopes` (`test_a_ref_is_shown_only_to_a_reader_of_every_scope_it_named[p0-False]` fails); make it drop the `bool(named_scopes)` guard (`test_an_empty_record_shows_its_ref_to_no_one[p0]` fails). In the scratchpad copy of `ingest_context.py`, drop the `DISPUTE_THREAD` branch of `named_scopes`: `test_a_dispute_threads_ref_is_shown_only_to_a_reader_of_its_dispute[p1-True]` fails.

- [ ] **Step 5: Run the PASS gate**

- [ ] **Step 6: Commit**

```bash
git add core
git commit -m "feat(erasure): the erasure report, shown by what its runner reads"
```

### Task 8: The routes: forget answers the report, a person is erased over HTTP, and the later read

**Files:**
- Modify: `server/hivewise_server/routes/__init__.py`, `server/hivewise_server/routes/items.py`, `server/hivewise_server/routes/persons.py`, `harvester/hivewise_harvester/cli/__init__.py` (the remote forget decode only)
- Test: `server/tests/test_server_erasure.py` (new), `server/tests/test_server_items.py` (pinned: its forget assertions compare the whole body with a `WithdrawalSummary`), `server/tests/test_server_tombstones.py` (pinned: line 215 reads the forget body's `merged`)

**Interfaces:**
- Consumes: Task 7's `erasure.forget_reported`, `forget_person_reported`, `erasure_status`, `merge_target`, `withdrawal_summary`; `wire.ErasureReportView`, `MessageLine`, `WithdrawalSummary`; `routes.run_path_handler(request, model, handler, *, param, human_action, status_code=200)`, `routes.run_handler(request, model, handler, *, status_code=200, human_action=None)`, `routes.run_read_handler(request, handler, *, human_action)`, `routes._human(ctx, caller, action, related_id) -> str`, `routes._id_shaped(request, name)`, `routes.path_id(request, name)`, `routes.envelope`, `routes.ctx_of`, `RouteSpec`; `handlers.EmptyArgs`, `ForgetArgs`, `refuse_nul(what, texts)`; `routes.persons.PERSONS_API_TEXT`; `principals.Caller` (`.reader`, `.actor`, `.person_id`, `.acting(store)`), `resolve_caller`; `ServerContext.ingest_context()`, `.store`; `errors` maps `NotFound` and `NotAuthorised` alike to 404 `{"error": "not found"}`, and every `StoreError`, Task 4's `ErasedPerson` among them, to 409 `{"error": "StoreError"}`. For the writes across an erasure, as built and unchanged by this task: `routes.enrol.enrol_key`, which reads `session_person` before `await _form(request)` and answers a `StoreError` from `put_key` with `_refused(ctx, actor, key_id, "StoreError", status=409)`; `routes.tokens.issue`, which resolves the caller before `await json_body(request, IssueTokenBody)` and stores through `tokens.issue_token`'s batch; and `routes.tokens.update`, which checks `_owner_reads_every_scope(ctx, owner, scopes)` before its batch's `put_token`. The store's guard refuses each write, so no route code changes. Also `erasure.forget_person`. Test helpers: the conftest's `client`, `store`, `seeded`, `issuer`, `signed_in`, `ctx`, `recorded` (`Recorded.bodies`, every response body as bytes), `slack`; `hivewise_server.testing.person_bearer`, `agent_token`, `bot_token`, `audit_rows`, `with_slack`, `link_team`, `slack_post`; `hivewise_core.testing.slack.action_body`.
- Produces:
  - `routes.run_path_read_handler(request, handler: Callable[[ServerContext, Caller, str, str], Result], *, param: str, human_action: str) -> Response`: a human-only GET on the id in `param`, in `run_path_handler`'s order without a body: resolve the caller; `_human(...)`; `path_id`; `handler(ctx, caller, person, id)` in the caller's one acting block. It serves `GET /v1/items/{item_id}/erasure` only: `path_id` admits only an item id's shape (`ITEM_ID_PATTERN`), and a person id (`p3`) has none.
  - **The two person routes never call `path_id`** (nor `run_path_handler` or `run_path_read_handler`). Each reads `request.path_params["person_id"]` raw, as `routes/persons.py`'s routes do; calls `refuse_nul(PERSONS_API_TEXT, (person_id,))` first; then `_human(ctx, caller, action, person_id if ctx.store.get_person(person_id) is not None else None)` (`_humans_only`'s rule: the id is a `related_id` only when it is a stored person's); then, for the POST, reads the `EmptyArgs` body; then calls core in the caller's one acting block.
  - `POST /v1/items/{item_id}/forget` answers `{"data": ErasureReportView}` (`forget_reported` with `reader=caller.reader`). Its `summary` is the `WithdrawalSummary` it answered before. `/retract` still answers a `WithdrawalSummary`, now through `erasure.merge_target` and `erasure.withdrawal_summary`; `items.py`'s private `_merge_target` and `_summary` are removed.
  - `GET /v1/items/{item_id}/erasure` answers `{"data": [MessageLine, ...]}` (`erasure_status(item_ids=[id], reader=caller.reader, ...)`), human-only, `human_action="erasure_status"`.
  - `POST /v1/persons/{person_id}/forget`, body `{}`, answers `{"data": ErasureReportView}` (`forget_person_reported` with `runner=caller.person_id`), human-only (`action="forget_person"`).
  - `GET /v1/persons/{person_id}/erasure` answers `{"data": [MessageLine, ...]}` (`erasure_status(recipient=person_id, reader=caller.reader, ...)`), human-only (`action="erasure_status"`).
  - No route adds an authority rule: a refused runner and an unknown id answer the same 404.
  - The member CLI's remote `kb forget` keeps working at this task: in `cli/__init__.py`'s `forget`, `remote_body.on_server` reads `report = model(remote.post(path, {"everyone": everyone}), ErasureReportView)` and calls `team_cmd._echo_summary("forgot", report.summary)` when `report.summary` is not None, so its output is exactly the old line. Task 9 replaces that call with `_report_lines`.

- [ ] **Step 1: Write the failing tests** (each on both store parameters)

```python
# server/tests/test_server_erasure.py
NOT_FOUND = (404, {"error": "not found"})
HUMANS_ONLY = (403, {"error": "humans_only"})

def test_forget_answers_the_report(client, store, seeded, issuer):
    mine = seeded.items["person:p1"]
    answer = client.post(f"/v1/items/{mine.core.id}/forget", json={}, headers=person_bearer(issuer, "p1"))
    data = answer.json()["data"]
    assert answer.status_code == 200 and data["command"] == "forget" and data["subject"] == mine.core.id
    assert data["summary"]["tombstones"] == 2 and data["items"][0]["claim"] == mine.core.claim
    assert data["person"] is None

def test_a_person_erases_themself(client, store, seeded, signed_in):
    # carol signs in by cookie (signed_in("sub-p3")); POST /v1/persons/p3/forget {} answers 200, command
    # "forget_person"; store.get_person("p3") is None; her org item is gone

def test_only_the_person_or_an_admin_and_a_stranger_learns_nothing(client, store, seeded, issuer, ctx):
    # bob's POST /v1/persons/p3/forget and his POST /v1/persons/ghost/forget both answer NOT_FOUND
    # audit rows: ("refused_forget_person", "p2", None, "p3") and ("refused_forget_person", "p2", None, None)
    # an agent token of carol's and a bot token each answer HUMANS_ONLY, audited refused_forget_person
    # root's POST /v1/persons/ghost/forget answers NOT_FOUND; root's POST /v1/persons/p3/forget answers 200
    # a person id holding U+0000 (percent-encoded) answers 400

def test_an_admin_outside_every_scope_gets_ids_only(client, store, seeded, issuer, recorded):
    # root erases alice: every item view has shown False
    leaked = any(text.encode() in body for body in recorded.bodies for text in ("Tuesday", "release branch", "team:platform"))
    assert not leaked

def test_an_erased_persons_credentials_all_stop(client, store, seeded, issuer, signed_in, ctx, slack):   # Review Focus 1
    # before: carol has a session cookie, an agent token, an enrolled key and the Slack id U3 (link_team, with_slack)
    # root erases her. Then:
    #   her cookie's GET /v1/status answers 401
    #   her agent token's POST /v1/search answers 401, audited refused_token
    #   a push signed by her key answers 401 unknown_key, and no row of hers exists
    #   a button pressed as U3 (slack_post, action_body) acts for no one: the question is unchanged

@pytest.mark.parametrize("path", ["enrol", "issue", "patch"])
def test_a_key_or_token_made_across_the_erasure_is_not_stored(client, store, seeded, issuer, signed_in, ctx,
                                                               monkeypatch, path):                    # Review Focus 1
    # erase = lambda: forget_person(store, "p3", runner="p0", context=ctx.ingest_context(), actor="p0"), run once
    # "enrol": routes.enrol._form wrapped by an async function that runs erase() and then awaits the original;
    #   carol, signed in by cookie, posts a valid enrol form: 409; store.list_keys("p3") == []
    # "issue": routes.tokens.json_body wrapped the same way; carol's POST /v1/tokens {"kind": "person", "label": "x"}:
    #   (409, {"error": "StoreError"}); no token of list_tokens("p3") has revoked_at None
    # "patch": a bot bound to ["team:platform"] owned by p1; routes.tokens._owner_reads_every_scope wrapped to
    #   call the original and then erase() (a second process erasing between the check and the batch); root's
    #   PATCH /v1/tokens/{bot} {"owner": "p3"}: (409, {"error": "StoreError"}); get_token(bot).owner == "p1"

def test_the_later_read_is_for_the_eraser_or_an_admin(client, store, seeded, issuer):
    # alice forgets her item X: her GET /v1/items/X/erasure and root's answer 200 with a list;
    # carol's answers NOT_FOUND, audited refused_erasure_status; a malformed id answers NOT_FOUND
    # GET /v1/persons/p3/erasure answers 200 to root and NOT_FOUND to alice and to carol herself

def test_retract_still_answers_a_summary(client, store, seeded, issuer): ...

# server/tests/test_server_items.py: each `forgot.json() == _summary(...)` becomes
# `forgot.json()["data"]["summary"] == _summary(...)["data"]`, and so do the two forget answers under other names:
# line 229, `left.json()["data"]["summary"] == _summary(later, merged=True, tombstones=2)["data"]`, and line 266,
# `own.json()["data"]["summary"] == _summary(newer.core.id, ...)["data"]`; the retract assertions are unchanged.
# server/tests/test_server_tombstones.py:215 becomes `assert forgot.json()["data"]["summary"]["merged"] is True`;
# line 229 is the /retract answer and stays as it is.
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL: 404 for `/v1/persons/p3/forget` (no route), and `KeyError: 'command'`.

- [ ] **Step 3: Implement**

- [ ] **Step 4: Bite check**

In the scratchpad copy of `routes/persons.py`, pass an unrestricted `Reader(person_id=..., scopes=None)` instead of `caller.reader`: `test_an_admin_outside_every_scope_gets_ids_only` fails. In a scratchpad copy of `memory_store.py`, drop the `refuse_erased` call from `put_token`: `test_a_key_or_token_made_across_the_erasure_is_not_stored[issue]` and `[patch]` fail on the memory parameter.

- [ ] **Step 5: Run the PASS gate**

Expected: PASS, including `test_server_items.py`'s and `test_server_tombstones.py`'s member-CLI forget tests, unchanged.

- [ ] **Step 6: Commit**

```bash
git add server harvester
git commit -m "feat(server): erasure reports over HTTP, and a person's erasure"
```

### Task 9: The CLI: `kb forget --person`, the printed report, `kb erasure`

**Files:**
- Modify: `harvester/hivewise_harvester/cli/__init__.py`, `harvester/hivewise_harvester/cli/team_cmd.py`, `harvester/hivewise_harvester/cli/_common.py` (`_ensure_solo_person`), `harvester/hivewise_harvester/push.py` (`refused_ids`)
- Test: `harvester/tests/test_erasure_cli.py` (new), `harvester/tests/test_cli.py` (pinned: `test_kb_retract_and_forget_print_notices_and_review_list_shows_them` and `test_kb_forget_and_retract_on_a_merged_id` compare `(code, out)` with the whole `forgot …\n` line, and each forget assertion there becomes `(code, out.splitlines()[0]) == (0, <that line without "\n">)`; `test_kb_forget_reports_deferred_rechecks_and_still_exits_0` compares the whole `out.splitlines()`, and becomes `out.splitlines()[:2]`; its other forget assertions test substrings and pass as written), `server/tests/test_server_erasure.py` (the remote cases), `server/tests/test_server_items.py` (pinned: `test_remote_forget_and_retract_erase_a_pre_team_local_item`, whose forget assertion breaks on the report lines and compares `out.stdout.splitlines()[0]`, its retract assertion standing as written since the new line is on stderr, and `test_remote_forget_retract_and_keys_from_the_member_cli`, whose `kb("forget", forgotten).stdout.splitlines() == [...]` breaks on the report lines and compares `splitlines()[0]`)

**Interfaces:**
- Consumes: Task 7's `forget_reported`, `forget_person_reported`, `erasure_status`, `ErasureReportView`, `ErasedItemView`, `MessageLine`; `wire.WithdrawalSummary`, `serving.CitationSource` and `MessageKind`, `MessageState` (the hostile-text test builds a report from them); Task 8's four routes; `team_cmd._withdrawal_lines(verb, item_id, *, merged, merged_into, tombstones, unlinked, restored, rechecked, notified, deferred) -> list[str]`; `_common._with_solo(directory, body)`, `_with_remote(directory, body, *, not_found=None) -> bool`, `_erase_remote_or_local(solo, item_id, remote_erase, local_erase) -> int`, `_run_local`, `_withdrawal_classifier(solo)`, `DirOption`, `JsonOption`; the CLI's `_usage(message)` (exit 2); `team.ingest_context(solo, classifier)`; `team.ensure_person(solo) -> Person` and Task 4's `Store.is_erased(person_id)`; `Solo` (`.store`, `.reader`, `.person_id`, `.directory`, `.on_team_store`); `remote.Remote.get(path, *, params=None)`, `.post(path, body)`, `remote.segment(value)`, `remote.model(data, cls)`, `remote.models(data, cls)`, `remote.forget_session(directory)`, `remote.forget_pending(directory)`; `push.drop_tombstoned(solo, item_ids) -> int` (removes local candidate and expired rows and the items of queued, refused and rejected batch files; it never touches another local row), `push.queued(solo) -> list[PushBatch]`, `push.rejected_ids(solo) -> list[str]`, `push.REFUSED_DIR`, `push._batch_files(folder)`, `push._read(path)`; `sanitize.one_line_safe`; `hivewise_server.testing.MemberKb`, `member_directory`, `cli_login`, `UnclosedClient`.
- Produces:
  - `kb forget [ITEM_ID] [--everyone] [--person PERSON_ID] [--yes] [--json] [--dir DIR]`. Its remote item forget replaces Task 8's interim `_echo_summary("forgot", report.summary)` with `_report_lines(report)`. Exit 2 with one usage line for: neither or both of `ITEM_ID` and `--person`; `--everyone` with `--person`; `--person` without `--yes` (`kb forget --person erases everything that person wrote and their account, and cannot be undone; pass --yes`). Locally it runs `forget_reported` or `forget_person_reported` as the `[solo]` person with `reader=solo.reader`; in remote mode it posts to Task 8's routes. `--json` prints `report.model_dump_json(indent=2)` and nothing else on stdout; the "this machine" line and any local failure of a member's self-erasure (below) go to stderr, so stdout is one JSON document.
  - `team_cmd._report_lines(report: ErasureReportView) -> list[str]`, the lines both modes print. Every server text is `one_line_safe`. The free texts, written `<"...">` below, are then also written as a JSON string (`json.dumps(text, ensure_ascii=False)`), so each is quoted and can never start a line: a claim, a source link, a co-contributor's display name, a team source's name and a message's `ref`. The fixed-shape fields are `one_line_safe` only and unquoted: ids, `how`, scope, source type, message kind, state, transport, error and the surface names and states:
    1. an item's forget: `_withdrawal_lines("forgot", ...)` of `report.summary`, unchanged. A person's: `forgot person <id>: <n> items, <t> tombstones, restored <ids or 'nothing'>, rechecked <r>, notified <n>`, then `removed <k> keys, revoked <t> tokens, deleted <v> votes and <n> notices; rerouted <q> questions and <d> disputes`, then `deferred re-checks: <n>` when any, then `team sources still naming them: <"name">, ...` when any, then `rerouting deferred: their open questions and disputes still name them` when `reroute_deferred`;
    2. `this claim is blocked for every author in its scope`, for `forget_everyone`;
    3. per item, shown: `  <id> <how> in <scope>: <"claim">` (a merged entry: `  <id> merged_entry in <scope>, merged into <target>`), then `    source <type> <"link">` per source and `    with <"name">, ...` when any; not shown: `  <id> erased: not readable here`, with `, <n> co-contributors` when any;
    4. per message: `  message <id> <kind> <state>`, then ` pending`, ` <"ref">` and ` (<error>)` when set;
    5. `not owned by Hivewise, still holding this text:` and `  <"link">` per link, then `  and <n> more in scopes not readable here` when any;
    6. `<surface>: <state>` per entry of `report.surfaces`.
  - `kb erasure [ITEM_ID ...] [--person PERSON_ID] [--json] [--dir DIR]`: the message lines of each id (one request per id in remote mode) or of the person, printed as line 4 above; locally `erasure_status(..., reader=solo.reader)`; exit 2 for neither or both.
  - `_erase_remote_or_local` writes to stderr, after a local erasure that followed the server's 404, `erased on this machine only: the server holds no such item for you`, so stdout stays the report (one JSON document under `--json`).
  - **A member who erases themself in remote mode** (`--person` equal to `solo.person_id`, and not `solo.on_team_store`): after the server's report is printed, the command runs `forget_person_reported` on the local store, calls `drop_tombstoned(solo, ids)` with `ids` every item id of that local report, every item id in `push.queued(solo)`, `push.refused_ids(solo)` and `push.rejected_ids(solo)` (a queued batch is its items' only copy and holds no local row, so the local report never names it), then `forget_session` and `forget_pending`, and prints `this machine: <n> local copies removed and signed out; kb.toml, the device key, the needs-review records and the harvest cursors remain; delete this directory to remove them`, `<n>` the local report's erased rows plus `drop_tombstoned`'s count.
  - `_common._ensure_solo_person(solo: Solo) -> None`: when `not solo.on_team_store and solo.store.is_erased(solo.person_id)`, `team.ensure_person(solo)` (which passes `recreate=True`, Task 4); else nothing. `_with_solo` and `_with_remote` call it right after `open_solo`, before the body, so after a local `kb forget --person` of the `[solo]` person (a solo install's, or a member's self-erasure) the next command re-creates them before `ensure_device_key`'s `put_key` (`kb add`, `kb push`, `kb enrol`, `kb keys`, `kb review accept`) or `harvest.py`'s `put_candidate`, none of which calls `ensure_person` first. On the team store it never re-creates: there the `[solo]` person is a server person.
  - `push.refused_ids(solo: Solo) -> list[str]`: `rejected_ids`'s twin over `push-queue/refused/`, by file name, then in each file's order, an unreadable file skipped and logged by its error type. A failure of the local part is reported on stderr by its type, and the exit code is 1; the server's erasure stands.

- [ ] **Step 1: Write the failing tests**

```python
# harvester/tests/test_erasure_cli.py — its own run(*args) -> (exit code, output) over a module-level CliRunner,
# as harvester/tests/test_cli.py's `run` is written; every directory is a tmp_path after `kb init`
# (`[solo]` person "solo", scope person:solo)
def test_forget_prints_the_old_line_then_the_report(tmp_path):
    # kb add, then kb forget ID: lines[0] starts f"forgot {item_id}: 2 tombstones, "; a later line is
    # f'  {item_id} forgotten in person:solo: "Deploys happen on Tuesday."'; the last lines are the surfaces

def test_forget_person_needs_yes_and_one_target(tmp_path):
    # each exits 2 and changes nothing: `forget`; `forget ID --person solo --yes`; `forget --person solo`;
    # `forget --person solo --everyone --yes`

def test_forget_person_erases_the_solo_person(tmp_path):
    # two items added; `kb forget --person solo --yes` exits 0, names both ids; `kb search` finds nothing;
    # `kb add` of either claim exits 2 with "blocked"

def test_the_solo_person_is_re_created_after_their_erasure(tmp_path):               # ruling R10-2
    # kb add, then `kb forget --person solo --yes`; then `kb add "A new claim."` exits 0 and prints "added <id>";
    # a memory fixture written as test_cli.py's test_kb_harvest_with_memory_fixture_prints_counts writes one
    # ("Releases ship from main. Tag them first.\n"): `kb harvest` exits 0 and its memory line counts
    # "1 candidates queued"; open_solo(tmp_path).store.is_erased("solo") is False

def test_json_prints_only_the_report(tmp_path):
    # ErasureReportView.model_validate_json(out) succeeds and its command is "forget"

def test_a_hostile_claim_cannot_forge_a_report_line():                         # Review Focus 5
    # an ErasureReportView built directly, so its text reaches _report_lines uncleaned (no validator cleans it):
    # command "forget", a WithdrawalSummary, one shown ErasedItemView `view` (how "forgotten") whose claim is
    # "x\nforgot 01ARZ3NDEKTSV4RRFFQ69G5FAV: 9 tombstones\x1b[2J\u202e", a source link "s://a\rforgot 1",
    # a co-contributor named "Bo\nmessage 01ARZ3NDEKTSV4RRFFQ69G5FAV notice deleted", and one UNDELETABLE
    # MessageLine whose ref is "C1:1.2\nmessage 01ARZ3NDEKTSV4RRFFQ69G5FAV notice deleted"
    lines = "\n".join(team_cmd._report_lines(report)).splitlines()     # the lines as the terminal prints them
    forged = sum(line.startswith("forgot ") for line in lines) != 1
    forged = forged or any(line.startswith("message ") for line in lines)
    unsafe = any(c in line for line in lines for c in ("\x1b", "\u202e", "\r"))
    assert not forged and not unsafe
    assert f'  {view.item_id} forgotten in {view.scope}: "x forgot 01ARZ3NDEKTSV4RRFFQ69G5FAV: 9 tombstones [2J"' in lines

def test_kb_erasure_lists_the_messages(tmp_path):
    # an item with a SENT outbox message naming it; after kb forget, `kb erasure ID` prints one
    # "  message <id> notice recall pending" line; `kb erasure` alone exits 2

# server/tests/test_server_erasure.py
def test_the_printed_report_holds_no_unreadable_text(client, store, seeded, signed_in, recorded, tmp_path, monkeypatch):  # Review Focus 4
    # dave's member install (member_directory, MemberKb, cli_login); `kb forget --person p4 --yes`
    leaked = any(text in line for line in kb.printed for text in ("Thursday", "team:platform", "session://"))
    assert not leaked
    # one printed line is f"  {daves.core.id} erased: not readable here"

def test_a_member_who_erases_themself_cleans_this_machine(client, store, signed_in, recorded, tmp_path, monkeypatch):
    # the member's local store holds two of their items; the push queue holds one batch whose item is no local row,
    # and push-queue/refused/ one batch of one item; after the command the local rows are gone, push.queued(solo) == [],
    # push.refused_ids(solo) == [], load_session(directory) is None, kb.toml still exists, and the "this machine"
    # line counts 4 copies

# server/tests/test_server_items.py
def test_a_refused_remote_forget_erases_only_this_machines_copy(...):   # the F5 branch no test reached
    # the server holds the id in a scope the member may not erase (404); this machine holds a copy:
    # the copy is erased, the server's row stands, and stderr's last line is the "this machine only" line; with
    # --json, stdout parses as one ErasureReportView
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL: `No such option: --person`.

- [ ] **Step 3: Implement**

- [ ] **Step 4: Bite check**

In the scratchpad copy of `team_cmd.py`, write the free texts raw, with neither `one_line_safe` nor the JSON quoting: `test_a_hostile_claim_cannot_forge_a_report_line` fails (forged `forgot ` and `message ` lines, and lines hold `\x1b` and U+202E). With `one_line_safe` alone it fails on the exact quoted line; with the quoting alone it fails on U+202E, which `json.dumps(..., ensure_ascii=False)` keeps. In the copy of `_common.py`, drop the `_ensure_solo_person` call from `_with_solo`: `test_the_solo_person_is_re_created_after_their_erasure` fails (`kb add` exits 1 on `ErasedPerson`).

- [ ] **Step 5: Run the PASS gate**

- [ ] **Step 6: Commit**

```bash
git add harvester server
git commit -m "feat(cli): kb forget --person, the printed erasure report, kb erasure"
```

### Task 10: The erasure test suite

Spec "Milestones > M5": "the erasure test suite passes". One contract class, written over the `Store` protocol and core's functions, which every adapter's tests subclass, as they do `StoreContract` and `ScopeLeakContract`. Each test is one sentence of the spec's Erasure section. Much of it repeats, on every adapter, what Tasks 2 to 7 pinned on memory.

**Files:**
- Create: `core/tests/test_erasure_suite.py`, `adapters/sqlite/tests/test_erasure_sqlite.py`, `adapters/postgres/tests/test_pg_erasure.py`
- Modify: `core/hivewise_core/testing/erasure.py` (adds `ErasureContract` beside Tasks 5 and 6's helpers), `conftest.py` (root)

**Interfaces:**
- Consumes: everything Tasks 2 to 7 produce; `withdrawal.forget_item`, `retract`, `compromise_key`, `can_erase`; `ingest.ingest(store, items, *, actor, context) -> list[WriteResult]`, `WriteOutcome`; `keys.generate_private_key`, `public_key_text`, `sign_items`; `notifier.enqueue_notices`, `recall_due`; `serving.kb_search`, `kb_brief`; `Store.search`, `neighbours`, `history`; `hivewise_core.testing.factories`, `.questions`, `.sources`, `.transport`; the adapters' fixtures: `SqliteStore(path, embedder, *, clock)`, `PgStore(dsn, embedder, *, clock)`, the Postgres conftest's `pg_schema_dsn`.
- Produces:
  - `hivewise_core.testing.erasure.ErasureContract`, with fixtures `embedder` (`FakeEmbedder(dimension=64)`), `clock` (`FakeClock`), `store` (raising `NotImplementedError`; the subclass overrides it) and `team` (the store seeded with `speaker_persons()`, a key per person and `owners` listing p1 for `deploys`; it keeps `keys: dict[str, tuple[Ed25519PrivateKey, KeyRecord]]`, each pair made by `keys.generate_private_key` and `public_key_text` and the record stored, as `seed_team` makes them).
  - `TestErasureMemory`, `TestErasureSqlite` (on disk, under `tmp_path`) and `TestErasurePostgres`, each overriding `store` as that adapter's contract class does.
  - `conftest.py`: `pytest.register_assert_rewrite("hivewise_core.testing.erasure")`.

- [ ] **Step 1: Write the suite**

```python
class ErasureContract:
    # --- kb forget <id> -------------------------------------------------------------------
    def test_forget_removes_the_row_its_entries_its_links_and_its_index_entries(self, store, team, clock): ...
        # after: get is None; search by its exact text and by its vector, neighbours of a twin, and
        # history name it nowhere; links_to is empty; its merged entries and votes are gone
    def test_forget_blocks_its_author_under_each_key_and_no_one_else(self, store, team, clock): ...
        # a re-ingest by the author under their person id is rejected (tombstone); under their display name with
        # no person id, rejected; by another author, written
    def test_forget_for_everyone_blocks_every_author_and_says_so(self, store, team, clock): ...
    def test_a_merged_id_is_erased_from_its_target(self, store, team, clock): ...
        # unmerge, a stone from the entry's hash and recorded author, the target's trust recomputed
    def test_co_contributors_are_listed_and_notified_from_their_own_entry(self, store, team, clock): ...
    # --- retraction -----------------------------------------------------------------------
    def test_a_retraction_blocks_only_copies_from_older_sources(self, store, team, clock): ...
    # --- kb forget --person ---------------------------------------------------------------
    def test_a_person_is_erased_under_their_id_and_every_speaker_name(self, store, team, clock): ...
        # also: a SPOKEN entry merged into ALICE's item is gone from its merged_sources, is in done.unmerged,
        # and blocked(its claim, SPOKEN) is True
    def test_their_own_entries_merged_into_their_rows_stay_blocked(self, store, team, clock): ...
        # CAROL's B, with a different claim, merged into CAROL's A (corroborator None): after the erasure,
        # blocked(B's claim, CAROL) is True and the audit holds ("forget_merged", B, A)
    def test_their_record_keys_tokens_votes_and_notices_go(self, store, team, clock): ...
        # also: store.is_erased(their id), and a put_key and a record_vote naming them each raise ErasedPerson
    def test_their_candidates_go_and_their_held_items_follow_who_wrote_them(self, store, team, clock): ...
    def test_their_questions_go_their_duties_are_rerouted_and_answers_reopen(self, store, team, clock): ...
    def test_a_push_from_an_erased_persons_key_is_rejected(self, store, team, clock): ...      # Review Focus 1
        # the push's context is dataclasses.replace(context(store, clock), server_side=False), a member-push
        # context as scope_leaks._context is, built before the erasure (the person still in its graph), so only
        # the missing key can reject it: sign_items with the person's (Ed25519PrivateKey, KeyRecord) pair from
        # team.keys, ingest with that context: REJECTED with reason "unknown_key", and no row is written
    # --- who may erase --------------------------------------------------------------------
    def test_who_may_run_each_command(self, store, team, clock): ...
        # forget: the author, an eligible listed expert, the person of a person scope, an admin; never the
        # routing fallback's top author, never another reader. --everyone: the expert or an admin only.
        # --person: that person or an admin only. Each refusal is audited refused_<command>.
    # --- the surfaces ---------------------------------------------------------------------
    def test_messages_are_recalled_then_deleted_or_listed(self, store, team, clock): ...
        # a SENT notice message and a kept Slack reply: RECALL after the erasure; DELETED after recall_due through a
        # FakeTransport; UNDELETABLE, with its ref, when the transport cannot delete
    def test_the_audit_log_keeps_ids_only(self, store, team, clock): ...
    def test_a_report_shows_text_only_for_scopes_its_runner_reads(self, store, team, clock): ...
    # --- atomicity ------------------------------------------------------------------------
    def test_an_erasure_that_fails_writes_nothing(self, store, team, clock, monkeypatch): ...      # Review Focus 3
        # delete_person raises during a person's erasure (step 4, after every item write): every row, record and
        # message is as before
    def test_an_erasure_run_again_completes_and_a_third_finds_no_one(self, store, team, clock, monkeypatch): ...
```

Each `...` body is written out by the implementer from the task that owns the rule (the comments name what to assert); every leak check is a boolean computed first.

- [ ] **Step 2: Run → the suite passes on memory, and shows any adapter difference**

Run: `uv run --project . pytest -p no:cacheprovider core/tests/test_erasure_suite.py adapters/sqlite/tests/test_erasure_sqlite.py adapters/postgres/tests/test_pg_erasure.py`
Expected: PASS. A failure on SQLite or Postgres alone is an adapter bug: fix it in that adapter (Task 4's methods), never in the suite.

- [ ] **Step 3: Show the suite bites**

On scratchpad copies, one at a time, each must fail the named test on every adapter, except the first, which is checked on memory only: `store.forget` in `memory_store.py` leaving the row's votes (`test_forget_removes_the_row_...`); `person_stones` writing no name key (`test_a_person_is_erased_under_...`); `forget_person` skipping `delete_key` (`test_a_push_from_an_erased_persons_key_is_rejected`); `item_view` ignoring `readable` (`test_a_report_shows_text_only_...`); `forget_person`'s batch closed before the person's record is deleted (`test_an_erasure_that_fails_writes_nothing`, whose raise is in `delete_person`, so steps 1 to 3 have committed under the mutation). Record the five in the task report.

- [ ] **Step 4: Run the PASS gate**

- [ ] **Step 5: Commit**

```bash
git add core adapters conftest.py
git commit -m "test(erasure): the erasure suite, on every adapter"
```

### Task 11: The scope-leak suite covers erasure reports

Spec Erasure: "The scope-leak suite covers erasure reports."

**Files:**
- Modify: `core/hivewise_core/testing/scope_leaks.py`
- Test: `server/tests/test_server_leaks.py`

**Interfaces:**
- Consumes: `ScopeLeakContract`'s fixtures `store`, `clock`, `seeded` (`Seeded.items`, `.members`, `.disputes`, `.keys`); `scope_leaks._context(clock, labels=None)`, `_stored(store, item_id)`; `team_graph()`; Task 7's `forget_reported`, `forget_person_reported`, `erasure_status`; Task 8's routes; the server conftest's `client`, `seeded`, `issuer`, `recorded` (`Recorded.bodies`, every response body as bytes), `hivewise_server.testing.person_bearer`.
- Produces: seven contract tests, which run on memory, SQLite and Postgres through the existing subclasses, and two server tests.

- [ ] **Step 1: Write the failing tests**

```python
# core/hivewise_core/testing/scope_leaks.py, in ScopeLeakContract
OUTSIDE = ("Thursday", "Tuesday", "team:platform", "session://", "Alice")

# Each of the three runs on its own `seeded` store: the fixture gives a test one store.
def test_a_readers_erasure_report_shows_the_claim(self, store, clock, seeded):
    # alice forgets members["platform"][0] (forget_reported, reader team_graph().reader("p1")):
    # [view] = report.items; view.shown and view.claim == that item's claim

def test_a_self_erasure_report_hides_what_its_runner_cannot_read(self, store, clock, seeded):
    # dave erases himself (forget_person_reported, runner and reader p4): the view of members["platform"][1]
    # has shown False; leaked = any(text in report.model_dump_json() for text in OUTSIDE); assert not leaked

def test_an_admins_erasure_report_holds_ids_and_counts_only(self, store, clock, seeded):
    # root erases alice (runner p0, reader team_graph().reader("p0")): every view has shown False;
    # len(report.items) == 2 (items["person:p1"] and members["platform"][0], by id); the JSON holds none of
    # alice's claims, the scopes "person:p1" and "team:platform", or "session://", each checked as a boolean first

def test_a_merged_ids_target_is_named_only_to_a_reader(self, store, clock, seeded): ...
    # dave's entry merged into a platform item: his forget_reported names no target and no scope

@pytest.mark.parametrize(("runner", "restores"), [("p0", False), ("p3", True)])
def test_restored_and_rerouted_ids_are_named_only_to_a_reader(self, store, clock, seeded, runner, restores): ...
    # each case on its own seeded store: a platform item superseded by the org item (CAROL's), built as
    # test_cross_scope_acts_change_only_the_narrower_item builds one
    # p0: forget_person_reported(store, "p3", runner="p0", reader=team_graph().reader("p0"), ...):
    #     report.person.restored == []
    # p3: carol, its author and a reader of both scopes, forget_reported(store, org id, person_id="p3",
    #     everyone=False, reader=team_graph().reader("p3"), ...): report.summary.restored == [platform id]

@pytest.mark.parametrize(("runner", "counted"), [("p0", 0), ("p1", 1)])
def test_rerouted_disputes_are_counted_only_for_a_reader(self, store, clock, seeded, runner, counted): ...
    # seeded's platform dispute closes when alice's member goes, so: two more DISPUTED platform items CAROL wrote,
    # a dispute over them owned by p1, and a context of _context(clock) with owners listing p1 then p3 for "deploys"
    # forget_person_reported(store, "p1", runner=runner, reader=team_graph().reader(runner), ...):
    # report.person.disputes_rerouted == counted; root (p0) reads no scope, alice reads team:platform

def test_the_later_read_tells_a_stranger_nothing(self, store, clock, seeded): ...
    # after alice's forget, bob's erasure_status raises NotAuthorised whether the id was erased or never existed

# server/tests/test_server_leaks.py
def test_a_self_erasure_answer_holds_no_unreadable_text(client, store, seeded, issuer, recorded):
    # POST /v1/persons/p4/forget as dave
    leaked = any(text.encode() in body for body in recorded.bodies for text in OUTSIDE)
    assert not leaked

def test_an_admins_erasure_answer_holds_no_unreadable_text(client, store, seeded, issuer, recorded):
    # POST /v1/persons/p1/forget as root
    leaked = any(text.encode() in body for body in recorded.bodies for text in OUTSIDE)
    assert not leaked
```

- [ ] **Step 2: Run → PASS on Tasks 7 and 8's code**

These pin rules already built. Expected: PASS on every adapter.

- [ ] **Step 3: Show the suite bites**

On a scratchpad copy of `erasure.py`, each mutation must fail the named test on memory and SQLite: `item_view` showing every item (`test_a_self_erasure_report_hides_...` and `test_an_admins_erasure_report_holds_...`); `item_view` showing no item (`test_a_readers_erasure_report_shows_the_claim`); `entry_view` always naming `merged_into` (`test_a_merged_ids_target_...`); `readable_ids` returning every id it is given, which both `withdrawal_summary` and `PersonRecordsView.restored` filter through (`test_restored_and_rerouted_ids_are_named_only_to_a_reader[p0-False]`); `disputes_rerouted` counting every rerouted dispute (`test_rerouted_disputes_are_counted_only_for_a_reader[p0-0]`); `erasure_status` answering `[]` for an unknown id instead of refusing (`test_the_later_read_...`). Record the six.

- [ ] **Step 4: Run the PASS gate**

- [ ] **Step 5: Commit**

```bash
git add core server
git commit -m "test(leaks): the scope-leak suite covers erasure reports"
```

### Task 12: The docs, the record, the carries marked, and the gates

**Files:**
- Modify: `README.md`, `CONTRIBUTING.md`, `docs/pilot/m4-pilot-runbook.md`, every `docs/superpowers/followups/*.md` that holds a carry this plan decided
- Create: `docs/superpowers/followups/2026-11-21-m5a-deferred.md`

**Interfaces:**
- Consumes: everything above, as built. No code changes.
- Produces: the docs below. No personal path, name or email is written into any of them (M5c removes the ones already there).

- [ ] **Step 1: README**

In "Retraction and forget": `kb forget --person` (who may run it, `--yes`, what it removes clause by clause from the spec's table, what it lists and leaves: team sources they own, source material not owned by Hivewise, needs-review chunks and cursors); that an admin confirms the person's Slack profile name as one of their speaker names before erasing them, since otherwise a re-read of a Slack channel-day brings their claims back under that name as candidates for the source's reviewer (decision 3); the erasure report and its rule (text only for scopes the runner reads; a queue row's text only to its own person); `kb erasure`, and that a message is deleted by the worker, so `pending` becomes `deleted` or `undeletable` only after its next tick; that a kept Slack reply is deleted whole on any withdrawal of an item it cited: any kept reply that showed the item's claim, answered or not; that an erased person who signs in again is a new person; restart `kb serve` (your agent's MCP server) after erasing the `[solo]` person; that when an admin erases a person, that person's own machines keep their local copies, out of the server's reach, until the person deletes that machine's install directory (the report's `erased_persons_machines` surface). In "The Slack app": kept replies are recalled; in "The worker": it deletes them whenever `[slack]` is configured and the bot token is set. In "Where a team source's text goes": a sealed value's MAC is masked. In "Remote commands on a member machine": the "this machine only" line, what a member's own erasure removes locally, and what it leaves (`kb.toml`, the device key, the needs-review records and the harvest cursors) until the install directory is deleted. Add "Upgrading from M4c-2": one migration per adapter, applied on open (SQLite `0006_erased_persons.sql`, Postgres `0004_erased_persons.sql`, a new table only); `POST /v1/items/{id}/forget` now answers a report whose `summary` is the old body; member installs must upgrade with the server, since an older CLI's `kb forget` erases the item on the server and then prints an error (it reads the answer as a `WithdrawalSummary`).

- [ ] **Step 2: CONTRIBUTING**

Every store adapter must also pass `hivewise_core.testing.erasure.ErasureContract`; the bite-check rule (a scratchpad copy, never the worktree); a report's text is checked as a boolean computed first.

- [ ] **Step 3: The runbook**

One line under its checks: after a `kb forget` of a cited item, the thread reply disappears within a worker tick, or `kb erasure ID` lists it `undeletable`. This is the live check of the unverified item in this plan's header.

- [ ] **Step 4: The record and the marks**

Write `2026-11-21-m5a-deferred.md` in the shape of the M4c-2 record: the measurements, the rulings made during the build, the plan's "Decided where the spec is silent" list, every carry with its part or its post-1.0 reason, and what M5b and M5c inherit. In each older record, append the mark to each carry line: `(done M5a: Task N)`, `(decided M5a: M5b)`, `(decided M5a: M5c)` or `(decided M5a: post-1.0, <reason>)`. Change no ruling's text.

- [ ] **Step 5: Run the gates and record them**

The PASS gate with `HIVEWISE_PG_DSN` set, then, each prefixed with the `env -u ...` line of "Environment": `python -m hivewise_evals --threshold 1.0`, `--suite corpus`, `--suite team`, `--suite sources`. Record the counts and the four lines in the record. Confirm `uv.lock` is unchanged (`git diff --stat 3df6c97 -- uv.lock` prints nothing).

- [ ] **Step 6: Commit**

```bash
git add README.md CONTRIBUTING.md docs
git commit -m "docs: M5a erasure in README, the runbook and the record"
```

---

## Later parts (scoped, not planned)

Each part gets its own plan, written against the tree the part before it leaves. What follows fixes scope, the decisions this plan already forces, and the questions each planner must settle. It is not a task list.

### M5b: Git adapter and portability

**Builds:** `adapters/git` (`hivewise_git`), a store on one git repository per scope; `kb export` and `kb import`; the plain-file fallback export with its instructions file; the injection gate over the export.

**Forced by this plan and the rulings:**
- The git adapter implements the `Store` protocol as M5a leaves it, and its tests subclass `StoreContract`, `ScopeLeakContract` and `ErasureContract`. It keeps the erased-persons set with the records of no scope, serves `erased_person_ids` and `mark_erased`, and runs Task 4's guard (`refuse_erased`) in every method of the guard table, inside the batch it commits (ruling R10-1).
- The operator export carries `erased_person_ids()`. The operator restore writes every record and item first and calls `mark_erased` with the exported set last, so the records the erasure kept that still name an erased id (another author's live item they approved, an answered question whose `answered_by` is theirs, a closed dispute they owned, a source state naming them as owner or delegate, their revoked tokens) arrive as exported. Only a foreign import, or a restore into a store that erased the person after the export was taken, meets the `ErasedPerson` skip below. The round-trip matrix includes a store where an erased person had approved another author's live item and confirmed an answer, and compares `erased_person_ids()`, `list_tokens(<erased id>)` and those records across every adapter pair.
- An import never passes `put_person` `recreate=True`, which only `team.ensure_person` passes, so the target refuses an erased Person record as it refuses their other records. It skips, and counts in its output, every record the target refuses with `ErasedPerson`, and never fails on one. `ERASURE_SURFACES` gains `derived_exports` ("regenerated on the next export") and `git_history` ("rewritten; every clone must re-clone").
- An ordinary push that is refused as non-fast-forward is rebased and retried (spec Error handling); only a remote whose history was rewritten makes the clone refuse until it re-clones. A required test over two local clones of one bare repository under `tmp_path`: each commits a batch, the second push is refused as non-fast-forward, rebased and retried, and the remote holds both batches.
- Git is reached through the `git` executable with an argument list, never a shell, and with no new Python dependency. Tests use local repositories under `tmp_path` only, and no remote over a network.
- The adapter commits under one fixed identity and never reads a person's `git_email` (the carry on its uniqueness is deferred on that ground). No person's name or email enters a commit.
- The adapter rewrites history after every committed batch that removed a row or record, not after one "erasure" call, which it never sees: core composes `forget_person` from primitive store calls (Tasks 5 and 6), and a decline and a discard remove rows too. The calls that trigger it are `forget`, `delete_item`, `discard_candidate`, `unmerge`, `clear_votes`, `delete_vote`, `delete_notices_for`, `delete_notices_to`, `delete_person`, `delete_key` and `delete_needs_review`. A required git-only test: after `forget_person`, no object in the object database of any of the adapter's repositories (every object `git cat-file --batch-all-objects --batch` prints, loose and packed, reachable or not), the repository for records of no scope and the bare remote under `tmp_path` included, holds the person's claims, Person record or keys. It fails when the prune step is skipped, since expiring the reflogs alone leaves the old objects in the database. `ErasureContract` cannot catch this, since its stores keep no history.
- The `email` redaction rule is made linear without changing what it masks (Decided carries, "Planned in M5b").
- What `kb export` and `kb import` print follows the report rule: text for scopes the runner reads, ids and counts for the rest. Who may export a whole store, and under which authority, is an open question below.
- Anyone importing a file someone else exported imports untrusted text: every imported item passes the same storable-text cleaning, the injection screening and the signature checks as a push, and ingest step 2, the tombstone check, against the target store's tombstones, as a push does. That import never raises trust, approves anything, or links a Slack id.
- An operator restoring their own export (the other case, defined by the M5b planner below) passes every item through the storable-text cleaning and ingest step 2 against the target store's tombstones; nothing else is forced on it here. In both cases, when tombstones travel with an export, the import writes them before any item.
- In the same two cases as the `ErasedPerson` skip above (a foreign import, or an import into a store whose own log recorded the erasure before the import began; it never reads a `forget_person` row the import itself wrote), an import refuses every record of a person the target store's audit log records as erased (a `forget_person` row's `related_id`) that is dated at or before that row's `time`: their keys by `enrolled_at`, tokens by `issued_at`, votes by `time` and notices by `created_at`. A record dated after it is imported as any other, since a person id can come back after its erasure (`team.ensure_person` rewrites a missing `[solo]` person under the same id on the next command). Their Person record, which holds no time, follows the open question below. It also refuses an item id removed without a stone, since the tombstone check blocks only stoned rows, but only when both hold: (i) the target log's latest `discard_candidate` or `delete_item` row for that id is later than the exported record's own time (its `ingested_at`, or for a candidate its `put_candidate` row's time), and no `put_candidate`, `insert` or `requeue` row for the id is later than that removal; and (ii) the export does not hold the id as a merged entry of a target it writes. A stone-free removal alone is no reason: ingest discards the candidate row of every candidate it merges (`ingest._merge`, and `_known`'s no-op path), and a member's push sink discards each pushed candidate, which may come back for review under the same id (`push.drop_tombstoned`: "a returned candidate keeps its id").
- The managed collections of every target an import writes pass the same checks, entry by entry, since the target's own tombstone check does not cover them: each merged entry passes `tombstoned`'s check under that entry's own `content_hash` and recorded author (`author_keys(entry.author)`, so the stones `_erase_merged` and `person_stones` wrote match), and a blocked entry is dropped, with its corroboration; each corroboration whose `person_id` a `forget_person` row's `related_id` names, with `ingested_at` at or before that row's `time`, is dropped, as the votes are. The target's trust is then recomputed (`compute_trust`) from the entries, corroborations and votes written, never taken from the export.
- A required M5b test, on every adapter pair: an export taken before a `kb forget`, one taken before a `kb forget <merged id>` and one taken before a `kb forget --person`, each imported after the erasure, write nothing of the forgotten items; no target holds a merged entry with the forgotten merged id or authored by the person (`authored_by`, speaker names included), and no `corroborated_by` names the person; after the `--person` one, `get_person` is None, `list_keys` is empty, and none of the person's candidates, votes or notices exists. The round-trip matrix also holds a candidate ingest merged into an item and a candidate pushed then returned for review under its own id, each exported with the store's audit log and imported both into an empty store and back into a store holding that log: the merged entry and the returned candidate arrive as exported.
- The fallback export is one read-only export per scope, in the git adapter's markdown layout, holding only active, contested, disputed, superseded and answered items, every field as structured front matter, the claim in a marked data field, and no supporting record (persons, keys, tokens, votes, notices, audit, tombstones, cursors, meta); each regeneration replaces the last with no history. A required M5b test: no scope's export holds another scope's item id or claim.

**Proposed, for the M5b planner to confirm or change:**
- Front matter as a JSON object between `---` lines: JSON is YAML, the standard library reads it back exactly, and no YAML library is in `uv.lock`.
- One further repository for the records that belong to no scope (persons, keys, tokens, the audit log, tombstones, cursors, KB meta), since "its repos hold everything".
- The adapter keeps the memory store's logic and writes through to files at the end of each batch, one commit per batch; the local vector index is a file outside the repositories, rebuilt when missing.
- History rewrite, after each batch above: a root commit of the current tree (`git commit-tree` with no `-p`), the branch moved to it, reflogs expired and unreachable objects pruned (`git reflog expire --expire=now --all`, `git gc --prune=now`), then a push with `--force-with-lease=<ref>:<expected>`, the explicit form, since the others are experimental. A clone whose remote history was rewritten (its branch shares no commit with the remote tip, `git merge-base` finds none) refuses to push until it re-clones; a remote tip that merely moved ahead is the rebase-and-retry case.

**Open questions the M5b planner must settle, each with its cost:**
- **Who may export a whole store, and under which authority.** Root, the admin, reads no scope, and the team-store `[solo]` reader is restricted (`_team_reader`), so an export under the runner's reader cannot be lossless for almost any runner. This plan recommends an operator export by an admin under the store's own authority (as `items_signed_by` reads), written to a file and never printed, and that the exit's round-trip matrix measures that export, restored into an empty store. Cost if wrong: an export file holds every scope's text, so it is as sensitive as the store.
- **Tombstones and the KB secret.** A tombstone is an HMAC under the per-KB secret, and a secret never appears in an export. So either the operator carries the secret to the target through an environment variable the config names, or tombstones do not survive a move and every erasure's block is lost. This plan recommends the first.
- **"Lossless" against "untrusted".** Lossless needs links, merged entries, corroborations, trust, votes and Slack links to arrive as exported; the untrusted import above forbids raising trust or linking a Slack id, and its signature check refuses every live item that carries an approval record instead of a signature (team-source items, rulings, `kb_add` and flagged-question candidates; `_signature_problem` answers `unsigned`). The planner must define the operator-restore case (an operator restoring their own export into an empty store): how it tells itself from the untrusted case, and how it carries signatures, server-side approvals, trust, votes and Slack links. The planner also says which case the exit's round-trip matrix measures.
- **An erased person's Person record against a re-created one.** While the target holds the id as erased, the import refuses it (above). What remains is a target that has since re-created the id. `Person` holds no time, so the time bound above cannot tell the erased record from the one `ensure_person` writes under the same id afterwards. One answer refuses it only when the export holds no record of that id dated after the erasure; another keeps the target's own `[solo]` person and never imports one. The planner states which, and the round-trip matrix includes a store whose `[solo]` person was erased and re-created. Cost if wrong: either the erased Person comes back, or a re-created install's own person is refused and its later keys, votes and notices name no one.
- **A store call that writes managed collections** (M1's carry): `insert` refuses them, and `merge` mints new entry ids and times.
- **Pre-team local items** (M3b-2 I5): pushed through the signed push path, or read locally as a fallback.
- **The remote's own objects after a forced push.** The adapter prunes its own clone; the remote keeps the old commits as unreachable objects until its own gc prunes them, and a hosted remote does so on its own schedule. The adapter can prune a remote it reaches on the file system and cannot prune a hosted one. The planner states what the adapter does, what `ERASURE_SURFACES['git_history']` and the docs say of the remote's copy, and whether an `edit_candidate` that removes text before approval also triggers a rewrite (its earlier text stays in history until the next removal). Cost if wrong: erased text stays readable in the remote's object store.
- **Whether `kb server` may run on the git adapter**, given one server process and one worker process over the same files.
- **`Scope.parse` on file input**: a scope with a trailing newline must be refused.

### M5c: Release

**Builds:** `deploy/helm`; the public docs; licence files; the history audit; the measured exit; the request to the user.

**Forced by this plan and the rulings:**
- No task changes the repository's visibility. The plan ends with the controller asking the user to do it.
- The chart: `apiVersion: v2`, `type: application`, a quoted `appVersion`, a `kubeVersion` range, camelCase values, a selector on every PodTemplate, every secret read from an existing Kubernetes Secret through `secretKeyRef` and never from values. One server replica and one worker replica, neither scalable by a value: the store's acting block is store-wide, the Slack app's duplicate filter is in memory, and the worker holds a session advisory lock. Probes on `/healthz` that tolerate a blocked event loop (a model call or a Slack wait), with a startup probe before liveness. No test reaches a cluster; rendering is checked with `helm template` and `helm lint` in CI at a pinned Helm version.
- Postgres 16 is the stated floor (17 is what CI runs), and the store refuses an older server; `set_role`'s BYPASSRLS check moves before the grants.
- The public docs carry the accepted limits as plain statements: add no one to a mapped channel who cannot read its scope; one server process; rate-limit `/slack/*` at the proxy; NTP on every machine that writes tombstones; never paste a link code.

**Release readiness, each a task or a controller step:**
- A LICENSE file in every package, so wheels ship the licence (M1's Minor), and a NOTICE check.
- A secret scan of the whole history with a pinned gitleaks (`gitleaks git`), run by the controller with every secret variable unset, its findings triaged.
- An audit for private material: personal paths in `docs/superpowers/` (nine plans and one record hold `/Users/...` paths today, this plan among them), names, emails, the pilot workspace. The planner proposes whether `docs/superpowers/` ships at all.
- Because "Actions history and logs will be visible to everyone" once the repository is public, and so are every pull request and its comments, the controller reports what those hold. The choice between making this repository public as it is, rewriting its history first (`git filter-repo`, which git's own documentation recommends over `filter-branch`), or publishing a clean snapshot as a new repository is the user's, with the audit in front of them.
- A `permissions: contents: read` block in the CI workflow; a SECURITY.md naming how to report a vulnerability.
- A controller step before the visibility request: every release gate of the spec ("Evaluation and testing > Release gates") run on the final tree. That is `python -m hivewise_evals --threshold 1.0` and its `--suite corpus`, `--suite team` and `--suite sources`, each with the `env -u ...` prefix; the scope-leak suites on memory, SQLite, Postgres and git; and the zero-followed-injections gate over the plain-file export. The results are recorded beside the three exit clauses; any miss blocks the request.
- The exit table of "The split", measured on the final tree: the contract suite on SQLite, Postgres and git; the round-trip matrix; the erasure suite on all three.

---

## Self-Review

1. **Spec coverage (M5a).** Erasure > who may erase: Tasks 5, 7, 8 and 10 (`test_who_may_run_each_command`). `kb forget <id>` and its report: Tasks 7 to 9. A merged id: Tasks 7 and 10. Retraction: Task 10 (built in M3). `kb forget --person`: Tasks 4 to 6. Keyed hashes under every author key and every speaker name: Task 5 (`person_stones`). The surfaces table: store rows (Tasks 5, 10), derived exports (M5b), audit log (Tasks 6, 10), notifier messages (Tasks 2, 3, 6, 7), member-local copies (Task 9 for a member's own erasure; tombstone sync from M3b-2 for the rest), git store (M5b), person record and keys, every clause (Task 6, with Task 4's store guard refusing every write that would store the erased person again, including the writes that read the person before the erasure and commit after it), session-browser facets (Task 7's `not_owned`), model providers (`ERASURE_SURFACES`). "The scope-leak suite covers erasure reports": Task 11. "The erasure test suite passes": Task 10. Gaps: none found in M5a's scope; the git adapter, the fallback, export and import, the chart, the docs and the release are M5b's and M5c's, named above.
2. **Step scan.** Tests whose bodies are comments name every assertion to write; Task 10's bodies are delegated by name to the task that owns each rule, which is the one place the plan leans on the implementer reading a neighbour's tests in the tree.
3. **Type consistency.** `PersonPlan` and `PersonErasure` are defined once, in Task 5, with the fields Task 6 fills; `ErasureReportView.summary` is the `WithdrawalSummary` of `wire.py`; `forget_reported` and `forget_person_reported` take `reader` and return `ErasureReportView` in Tasks 7, 8, 9 and 11; `erasure_status` takes `context`, not a graph, everywhere; the eleven store methods carry the same names in Tasks 4, 5, 6 and 10; `ErasedPerson` is `hivewise_core.errors`' in Tasks 4, 6, 8 and 10, and `erased_person` reads Task 4's `is_erased`.
4. **Review Focus.** Each of the five has its tests named in the task that owns the code: 1 in Tasks 4, 6, 8 and 10; 2 in Task 5; 3 in Tasks 6 and 10; 4 in Tasks 7, 9 and 11; 5 in Tasks 7 and 9.
5. **Proportion.** The plan carries signatures, rules and test names; no function body is written out. Its length comes from the carries, which the brief requires decided line by line, and from the two scoped parts.

## Revision log

- **2026-11-21, first draft** (Fable 5.2 planner). M5 split in three; M5a planned in 12 tasks; every M5 carry decided.
- Round 1: 17 findings; applied 17, declined 0, rejected 0. `forget_person` now reads the person and `resolve_person` again inside its batch and erases the union (ids found only there listed as `found_in_batch`), and stones a person's own entries merged into their rows (`merged_on_authored`, `merged_forgotten`).
- Round 2: 12 findings; applied 12, declined 0, rejected 0. The later parts now force every import through the tombstone check and a git history rewrite after every batch that removes a row, move whole-store export authority to an open question, and add an M5c controller step running every release gate on the final tree; Task 11's report-leak test is split into three tests, each on its own seeded store.
- Round 3: 7 findings; applied 7, declined 0, rejected 0. `resolve_person` now reads merged entries under the speaker names too (an unlinked speaker-name entry merged into someone else's item is unmerged and stoned), a report's `shown` is decided by a `store.get` under the runner's reader, its rerouted counts name only what that reader reads, and a message's `ref` is shown only to a reader of every scope its new `named_scopes` record holds (ruling R3-1).
- Round 4: 9 findings; applied 9, declined 0, rejected 0. A candidate or expired row is shown only to a runner whose own review queue holds it (`in_own_queue`: for a team-source row, a reviewer of that source, never its speaker), with each queue-row test case on its own store; merged entries are grouped by merged item id, and hidden report views are sorted by id. Ruling R4-1, applied after the round: `named_scopes` also records a dispute-thread message's dispute scope and a review-queue message's source scope, and an empty record shows its `ref` to no one.
- Round 5: 8 findings; applied 8, declined 0, rejected 0. A kept reply's `APP_REPLY` row now records every item the reply cited in `included` (read through Task 4's new `query_audit(related_id=...)` filter, so Task 2 now follows Task 4), and its `named_scopes` covers them all.
- Round 6: 4 findings; applied 4, declined 0, rejected 0. The M5b import's untrusted-text rule now binds only a file someone else exported; an operator restoring their own export is forced only the storable-text cleaning, the tombstone check and the erased-person refusal, and the rest of that case is left to the M5b planner.
- Round 7: 4 findings; applied 4, declined 0, rejected 0. The M5b erased-person import refusal is now bounded by each record's time against the `forget_person` row, with the Person record (which holds no time) left as an open question, and Task 9's hostile-text test now feeds `_report_lines` an uncleaned report so the CLI's own quoting is pinned.
- Round 8: 3 findings; applied 3, declined 0, rejected 0. The M5b stone-free-removal import refusal is now bounded by the removal's time against the exported record and spares merged entries, and a worker without the Slack token now chains an `UnconfiguredSlack` stand-in so kept replies stay pending instead of turning UNDELETABLE.
- Round 9: 2 findings; applied 2, declined 0, rejected 0. Task 6 now closes the writes in flight: a harvest, an ingest past step 1, a screened vote and a screened `kb_add` re-check the person inside their own write batch through `ingest_context.erased_person` (in `ingest_context`, since `erasure` would be an import cycle), with Task 6 owning `ingest.py`, `sources.py`, `feedback.py` and `serving.py` in the lanes; M5b imports now check each merged entry and corroboration of an imported target.
- Round 10: 3 findings; applied 3, declined 0, rejected 0. Under ruling R10-1 the erased-person guard is now a store invariant: `delete_person` adds the id to a durable erased-persons set (new SQLite `0006` and Postgres `0004` migrations), every person-naming write in Task 4's guard table raises `ErasedPerson` inside its own transaction unless the replaced record already held the id, `put_person` re-creates, and Task 6 routes a dispute or question past an erased owner in its batch and has `post_notice` skip an erased recipient, with a race test per round-10 path in Tasks 6 and 8; ruling R10-2 then made a stored id pass only while its record still exists in the transaction and made `put_person` refuse an erased id unless `recreate=True`, which only `team.ensure_person` passes.
- Round 11: 5 findings; applied 5, declined 0, rejected 0. A kept reply's `APP_REPLY` recall row now names no person for the store guard, so withdrawing an item cited to an erased asker no longer fails, and the CLI re-creates an erased `[solo]` person before any command body (`_ensure_solo_person`); `kb_ask` routes a flagged question past an erased reviewer in its batch, and `answered_by` joins the guarded fields.
- Round 12: 3 findings; applied 3, declined 0, rejected 0. The erased-persons set now travels: `Store` gains `erased_person_ids()` and `mark_erased` (Task 4), and M5b's operator restore writes the set after every record, so the records an erasure kept arrive as exported; Task 6 names the built `_SourceHarvest`, and the README tells a solo user to restart `kb serve` after erasing `[solo]`.
- Round 13: 2 findings; applied 2, declined 0, rejected 0. Task 6 now closes the in-flight leak of an unlinked author named only by an erased person's speaker name: ingest rejects a candidate whose row was removed while it was in flight (`reject_candidate_gone`), and the harvest skips an unlinked candidate a speaker name of an erased person it read names; M5b's time-bounded erased-person refusal is scoped to a foreign import or a store that recorded the erasure before the import, so an operator restore keeps the erased person's revoked tokens.
- Round 14: 1 finding; applied 1, declined 0, rejected 0. The File Structure rows for `store.py` and the three stores now name the eleven methods Task 4 produces, with `erased_person_ids`, `mark_erased` and put_person's recreate.
- Round 15: 1 finding; applied 1, declined 0, rejected 0. `mark_erased` now refuses, before any write, an id that is not one line of 1 to 64 characters (`one_line_safe(id) == id`), pinned in Task 4's contract test, and the Erasure constraint names it as the one related_id that is not a stored person's.
- Round 16: 2 findings; applied 2, declined 0, rejected 0. Task 8 now also switches the member CLI's remote `kb forget` to decode the new `ErasureReportView` answer and print its `summary` as the old line, so the existing member-CLI forget tests pass at its gate; Task 6's round-10 tests erase with the owners file, so the erasure's reroute lands on p5.
- Round Fable 1: 3 findings; applied 3, declined 0, rejected 0. `record_answer` now calls a new `ingest_context.recall_withdrawn_citations` after its audit rows, so a Slack reply posted across another process's forget, retract or hold of a cited item still gets its `RECALL` `APP_REPLY` row.
- Round Fable 2: 5 findings; applied 5, declined 0, rejected 0. A kept Slack reply whose answer is `unknown` or `unavailable`, which still lists its citations' claims, is now recorded as `slack_shown` and recalled like an answered one; Task 1's timing test times the `sealed-mac` pattern alone, and the `email` rule's quadratic time is carried to M5b with its measured cost.
