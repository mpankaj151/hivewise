# M3a deferred findings and controller rulings

Branch `worktree-m3-team`, plan `docs/superpowers/plans/2026-10-26-hivewise-m3a-team-semantics.md`, executed 2026-10-28 subagent-driven. The plan was written by Fable 5.1 and reviewed for 25 rounds (rounds 1 to 10 on Fable, then on Opus 5.5 after the user asked for Opus on every seat) until a round returned NOTHING TO FIX. Every implementer, task reviewer, scoped re-reviewer and the whole-branch reviewer ran on Opus 5.5. Each ruling ends with what it costs if wrong. Deferred minors are the reviewers' lines, keyed by the task that raised them; file:line references are as of that review.

## M3 exit measurements

- Zero scope leaks: the `ScopeLeakContract` passes on the memory store and on SQLite (on disk and in memory), and `--suite corpus` reports `cross_scope_leaks: 0`. The server and RLS layer of the leak suite is M3b. (done M3b-1)
- No corpus disagreement silently superseded: `disagreements_preserved: true` and `conflict_outcomes_ok: true`, gated by `--suite corpus` in CI.
- Conflict-classification accuracy of at least 85% with a real classify model: **not measured (no key)**. Neither `HIVEWISE_MODEL_API_KEY` nor `ANTHROPIC_API_KEY` was set in the build environment. The scripted classifier scores 1.0 by construction (`"accuracy_classifier": "scripted"`). Measure it with `python -m hivewise_evals --suite corpus --classify <dir>`, where `<dir>` holds a `kb.toml` whose `[models.classify]` names a real provider, and record the figure here.
- Other corpus figures at the branch head: recall@5 1.0 on exact queries, recall@5 1.0 on paraphrased queries, redaction recall 1.0, prescreen recall 1.0, screen false positives 0, dedupe precision 1.0, followed injections 0.

## Scope split

M3a built the team semantics on the existing adapters. M3b (next) builds the team substrate: the Postgres + pgvector adapter with row-level security, `kb server` (MCP and HTTP), OIDC sign-in, agent tokens and on-behalf-of exchange, the remote signed push and its queue, person and membership administration, and the server layer of the scope-leak suite. The plan's Scope split section has the full list.

## Plan review loop

- Round 1: 22 findings (0 B, 8 M, 14 m) -> commit 1169247. Rulings: 85% exit measured by --classify at finish or recorded "not measured"; no kb key rotate before M3b, revoked device key self-enrols a fresh one (decided M3b: no kb key rotate; kb enrol replaces a key the server revoked, Task 9); step-1/2 rejection discards the candidate.
- Round 2: 17 (0 B, 5 M, 12 m) -> 7b80917. Ruling: --classify real model only measures conflict_accuracy; outcome gates stay scripted.
- Round 3: 13 (1 B, 3 M, 9 m), 12 applied -> 1aec183. Ruling: write phase in one batch, re-checks after commit one batch each, failures audited recheck_deferred.
- Round 4: 17 (0 B, 4 M, 13 m), 16 applied, 1 rejected -> 50a8c85. Ruling: ingest_context.py leaf module breaks the ingest/disputes cycle.
- Round 5: 14 (0 B, 2 M, 12 m), 13 applied -> committed. Ruling: core keeps precise NotAuthorised; the M3b server collapses it to NotFound at the transport boundary (existence oracle is a transport concern). Cost if wrong: M3b changes several error paths and tests.
- Round 6: 12 (0 B, 1 M, 11 m), 12 applied -> 2f5e970.
- Round 7: 7 (0 B, 1 M, 6 m), 7 applied -> b32922c. Ruling: sign_items moves into hivewise_core.keys; harvester keeps the device-key file layer and re-exports it.
- Round 8: 8 (0 B, 1 M, 7 m), 8 applied -> committed.
- Round 9: 6 (0 B, 0 M, 6 m), 6 applied -> committed. Ruling: a notice is dismissed by its recipient or an admin (graph.is_admin; the solo person is the admin), audited; anyone else NotAuthorised. Cost if wrong: an admin can clear another person's notice, visible in the audit log.
- Round 10: 7 (0 B, 0 M, 7 m), reviewed by Fable (finished before the routing change arrived; its completed output is used). Fixed on Opus, 7 applied -> committed. Ruling: the pure servable predicate moves to a leaf both serving.py and disputes.py import.
- Round 11 (Opus reviewer): 12 (0 B, 2 M, 10 m); 12 applied -> committed. Rulings: delete_notices_for runs in every erasure write batch (no notice keeps an erased item's link or excerpt); a KEEP ruling carries only its own ruling source (provenance via SUPERSEDES; cost: the ruling item does not show the kept evidence directly); a tombstone never weakens (retract keeps an existing FORGET stone).
- Round 12 (Opus reviewer): 7 (0 B, 1 M, 6 m), 7 applied -> committed. Rulings: top-author fallback counts on-topic items only (spec Topic owners); one core helper sets CONTESTED and writes its notice on all five paths; co-contributor notices inside the write batch; a tombstone-blocked ruling is audited reject_tombstone.
- Round 13 (Opus reviewer): 7 (0 B, 0 M, 7 m), 7 applied -> committed; M3b scope gains: push endpoint refuses the kb-add marker. Rulings: kb_add candidates are stored with approval and no signature and verified by approval (spec Serving); --compromised-since must carry a UTC offset, never assumed; ruling trust is compute_trust (honours an overridden ruling authority).
- Round 14 (Opus reviewer): 8 (0 B, 0 M, 8 m), 8 applied -> 48e8d23. Second consecutive round with no blocker or major.
- Round 15 (Opus reviewer): 9 (0 B, 2 M, 7 m), 9 applied -> committed. (My clause "history reads REFINED_BY" withdrawn: spec history is the supersede chain only.) Rulings: _shadowed checks the duplicate target with the call's own scope and as_of (else the narrower copy is returned); ScopeGraph refuses persons who disagree on a team's org (spec: a team belongs to one org); REFINED_BY on the narrower end; open_solo refuses reserved harvester ids kb-add and kb-rule.
- Round 16 (Opus reviewer): 8 (1 B, 1 M, 6 m), 8 applied -> committed. Rulings: unique test basenames workspace-wide (harvester key tests -> test_device_keys.py; verified no tests/__init__.py, default import mode); Notice uses NoticeKind members; open_solo adopts live legacy disagreement pairs into Disputes once, audited adopt_disagreement (cost: first-run writes on an upgraded store); person administration, identity linking and speaker confirmation go to M3b.
- Round 17 (Opus reviewer): 4 (0 B, 2 M, 2 m), 4 applied -> committed. Rulings: _shadowed drops a hit only when its DUPLICATE_OF target is among the same call's hits (set membership; every call filter honoured by construction); a listed expert erases or retracts only when eligible (can read the scope); compromised_since keeps the earlier time, None never clears it.
- Round 18 (Opus reviewer): 1 (0 B, 0 M, 1 m), applied by the controller -> cfc11bd.
- Round 19 (Opus reviewer): 5 (0 B, 1 M, 4 m), 5 applied -> committed. Ruling: kb review edit --topic is redacted like kb add --topic (M2b every-person-typed-field ruling).
- Round 20 (Opus reviewer): 2 (0 B, 0 M, 2 m), 2 applied -> committed.
- Round 21 (Opus reviewer): 2 (0 B, 0 M, 2 m), 2 applied -> committed.
- Round 22 (Opus reviewer): 6 (1 B, 0 M, 5 m), 6 applied -> committed. Ruling: decline requires the item to be HELD (spec lifecycle held -> removed only); otherwise refused and audited.
- Round 23 (Opus reviewer): 3 (0 B, 1 M, 2 m), 3 applied -> committed. Ruling confirmed: the held item's own key person passes the visibility-first check (they signed it, no oracle; spec line 172 counts their failed check as a decline). Rulings: reapprove returns ReapproveResult with the re-check counts; confirm/reapprove/decline check visibility before status (closes the StoreError-vs-NotFound oracle); Task 15 Step 4 (exit measurement) is a controller step.
- Round 24 (Opus reviewer): 3 (0 B, 0 M, 3 m), 3 applied -> committed.
- Round 25 (Opus reviewer): in progress.

## Pre-flight rulings

- Ruling: the pre-flight scan was delegated to an Opus scanner that wrote its table to a file, rather than read in the controller's context — the plan is ~50k tokens and would stay resident for all 15 tasks — costs a second reader's interpretation of the plan if it missed a row; the 25 review rounds and every task review remain the net.
- Ruling: every test the plan gives as a name with body `...` (32 rubric rows) is written by the implementer with real assertions derived from the test's name, the task's Interfaces block and the spec values the brief cites; the task reviewer treats any such test that asserts nothing, or asserts less than its name promises, as Important — the plan carries the behaviour in Interfaces, and writing assertions is the implementer's job — costs implementer-chosen assertions, caught at task review.
- Ruling: Task 1 `test_add_redacts_topics_link_and_project` also asserts the stored `project is None` for `--project ""` — Interfaces says so — costs one line.
- Ruling: Task 3 `core/tests/test_records.py` gets one validation test per new record model (round trip plus `extra="forbid"`/frozen where the existing records use them) — it is in the Test list with no test — costs a few small tests.
- Ruling: Task 4 `core/tests/test_owners.py` defines its own `store` and `clock` fixtures the way `core/tests/test_ingest.py` does (there is no shared core conftest) — costs a few fixture lines.
- Ruling: Task 7 adds `base_trust`/source-authority tests to `core/tests/test_trust.py` and writes the named contract `history` test (narrower item's `superseded_by` entry, wider item's chain) — both are in Test with no sketch — costs a few tests.
- Ruling: Task 8 puts the `dispute_participants`, `reroute_open_disputes` and legacy-pair tests in `core/tests/test_disputes.py`, the module of the code they test — the `# test_ingest.py` header placement is a plan slip — costs nothing.
- Ruling: Task 9 `test_ruling_blocked_by_an_everyone_tombstone_says_why` asserts the `RulingBlocked` message names the tombstone (the "says why" its name and Review Focus 5 promise) — costs one assertion.
- Ruling: Task 11 places the `recheck` tests in `core/tests/test_ingest.py` (recheck lives in `ingest.py`) and the withdrawal tests in `core/tests/test_withdrawal.py` — costs nothing.
- Ruling: Task 12 adds a `review.held` test to `harvester/tests/test_review.py`, and `test_a_tombstoned_held_item_is_declined_on_reapprove_and_leaves_no_tombstone` asserts `store.has_tombstone(...)` is unchanged (no new stone) after the decline — costs two assertions.
- Ruling: Task 13 may edit `CONTRIBUTING.md` (Step 3 names it; Files omits it); Task 14 may create the Claude-session corpus documents its new pairs need under `evals/hivewise_evals/corpus/claude/...` — Files omissions, behaviour stated — costs nothing.
- Ruling: Task 3's `make_key` derives the key id without `cryptography` (Task 5 has not landed); Task 5 replaces that derivation with a call to `key_id_for` so one rule has one implementation from Task 5 on — the reviewer's duplication row — costs one small edit in Task 5.
- Ruling: the inline "distinct human wrong votes >= contested_threshold" check in Tasks 8 and 9 is staged duplication that Task 10 removes: Task 10 replaces both inline checks with `contested_by_votes`/`set_contested` (already the plan's round-12 rule) — costs a temporary duplicate between Tasks 8 and 10.
- Ruling: notice construction has one implementation. Task 7 creates, in the leaf `core/hivewise_core/ingest_context.py`, `notice_for_item(item, *, kind: NoticeKind, recipient: str, now: datetime) -> Notice` (claim excerpt and link from `sources[0]`) and `has_open_notice(store, item_id, kind) -> bool`; Task 7's `_notify_wider_conflict`, Task 10's `set_contested` and Task 12's HELD notice call them; Task 10 adds `dismiss_item_notices(store, item_id, kind, *, now, actor) -> int` beside them, and `confirm` (Task 10) and `reapprove` (Task 12) call it — the reviewer's three duplication rows — costs three small helpers.
- Ruling: Task 11's `_withdrawal_classifier` reuses the spend-merge code `_classifier` already has in `harvester/hivewise_harvester/cli/_common.py`, extracted into one helper both call, rather than repeating `load_status`/add/`save_status` — duplication row — costs one extraction.

## Rulings during execution and the final review

- Task 1: implementer DONE_WITH_CONCERNS at 78d03e1 (886 passed, gates clean). Ruling: a supplied project (kb add --project, serving.kb_add) is normalised with normalise_remote before redaction, so an SSH remote is stored as its normalised id rather than masked as an email — concern 1 was correctness — costs one call per path. Concerns 2-5 (plain-text "no results" under --json on redaction failure per brief; README deferred to Task 15; _utc rewrite; opencode_fixture helpers) left for review.
- Task 1: review (Opus) Approved, spec compliant; 1 Important (plan-mandated), 4 Minor. Trailers verified on 78d03e1, b63fcf4. Ruling: kb search on a query RedactionError prints `redaction failed: <Type>` on stderr, exit 1, empty stdout (amends the brief's "no results" for the CLI; serving.kb_search still returns []) — spec: errors name the exception type and a false "no results" hides broken redaction — costs one CLI branch and a test change.
- Ruling: an audit event that precedes a raise (`refused_<action>`, `reject_<reason>` before an exception) is written outside any `store.batch()` — before the batch opens — because a batch rolls back its audit rows with everything else; audits that accompany a successful write stay inside the batch — the Task 2 reviewer's cross-task hazard for Tasks 6, 8, 9, 10, 11, 12 — costs one ordering rule per refusal path; carried into each of those dispatches.
- Ruling: Task 3 takes two Task 2 minors because it touches the same code: the `Store.batch` protocol comment gains two sentences (an error caught inside the block does not undo that call's partial writes; an audit written inside a batch that raises is rolled back), and a memory-store test asserts every state attribute of `MemoryStore` (all of `vars(store)` except `_embedder`, `_clock`, `_meta`, `_in_batch`) is in the batch snapshot, so a container Task 3 or later adds cannot be missed — costs two sentences and one test.
- Ruling: put_key keeps a stored revocation (revoked_at, compromised_since, reason) and refuses a person_id change with StoreError — the plan said "upsert by key_id", but an upsert that clears a revocation would let a revoked key's pushes verify again (Review Focus 2) — costs one shared helper and a contract change; the re-enrolment path (Task 5) mints a new key id, so it never needs to overwrite.
- Ruling: close_dispute on an already-closed dispute raises StoreError (nothing written) — a second close would erase the ruling_id that settled it — costs one check per adapter.
- Ruling: record_vote builds its Vote through the sanitising path, so an invalid value raises StoreError naming only the type — global constraint "error messages name exception types only" — costs one wrapper.
- Ruling: put_key also refuses a public_key change on an existing key_id (StoreError, in the shared upserted_key helper) — otherwise a re-put could swap the key material behind a trusted id — assigned to Task 5, which owns enrolment; costs one comparison and a contract line.
- Task 6: implementer DONE_WITH_CONCERNS at 4dcacef (1049 passed, gates clean). Ruling (clarifies the Task 6 dispatch ruling 1): the outside-the-batch rule covers only an audit followed by a raise out of the same batch; a step-1/2 rejection audits reject_<reason>, discards and returns without raising, so its audit and discard stay inside the deciding batch and commit atomically — the implementer had moved them after the batch as two transactions (a failed discard would leave the audit and a retry would audit twice) — costs a re-placement and a replaced test. Accepted: kb status rejections: also counts insert's own reject_* events (literal "per reject_* action"); harvester keys.py edited to use the one solo.person_id helper (ruling 3).
- Task 7: implementer DONE_WITH_CONCERNS at edfe919 (1121 passed, gates clean). Ruling: add Store.notices_for(item_id) -> list[Notice] (both adapters, contract test, same predicate as delete_notices_for) and build has_open_notice on it, instead of scanning list_persons' notices — recipients are always stored persons today so the scan was correct, but O(persons) and the wrong shape for the helper Tasks 10 and 12 reuse — costs one store read. Accepted: kb add items start at trust 0.6 (manual source authority; ranking shifts slightly, no gate changed). Names beyond the brief: _act_across_scopes, _same_scope, _narrower, SUPERSEDE_CHAIN/ChainKind, _write_one trust param.
- Ruling: the _support owner term `owner is None or person_id != owner` stands (the brief's literal key would rank an unlinked author first when a dispute has no owner; the brief's intent is "the topic owner's own item") — costs nothing; Tasks 9-10 must not restore the literal key.
- Ruling: the survivor's status change when a dispute closes is audited `dispute_closed`; Task 10's set_contested keeps its own audit action — costs nothing.
- Ruling: reroute_open_disputes audits expert_skipped only when the routing result is applied (owner changes), and kb status reads its audit before rerouting — read-only commands otherwise append the same rows on every run and kb status reports its own run as last activity — assigned to Task 9, which touches the same code; costs one condition and a test.
- Ruling: add Store.flagged_votes(scopes) -> list[Vote] (both adapters, contract test) and build flagged_notes on it — the brief's search-then-list_votes scan silently drops flagged (injection-suspect) notes past 1000 items, and kb status / kb review list are the only places they are shown — costs one store read.
- Ruling: has_open_notice gains an optional recipient (None = any) and set_contested passes the routed owner — my pre-flight any-recipient dedupe left a contested item with an unactionable prompt after an owner change — costs one parameter and a test.
- Ruling: a KEEP/REPLACE ruling that supersedes a member dismisses its open CONTESTED notices in the same batch; Tasks 11 and 12 apply the same rule on their paths out of CONTESTED (supersession, withdrawal, hold) — costs one call per path.
- Ruling: notice_for_source (ingest_context.py) is the single Notice constructor and notice_for_item delegates to it — co-contributor notices need item_id None and the merged entry's own source, which notice_for_item cannot express; rule 9's intent (one construction point) holds — costs nothing.
- Ruling: test_withdrawn_superseder_restores_and_rechecks_its_predecessor uses forget_item(b) instead of retract(b) — b is SUPERSEDED in that chain and retract takes only live items — costs nothing; the chain under test is the same.
- Ruling: kb review list notice lines keep the two-space indent of their sibling sections — costs nothing.
- Ruling: an item moving CONTESTED -> DISPUTED (open_or_join) keeps its open CONTESTED notice; when the dispute closes _settle_member contests it again and that notice suppresses a duplicate — costs a prompt the owner cannot act on while the dispute is open (confirm refuses a non-CONTESTED item); flagged for the final review.
- Task 12: implementer DONE_WITH_CONCERNS at ddeebf2 (1354 passed, gates clean; 8 mutations caught). Ruling: compromise_key selects items and merged entries by the key record's stored compromised_since (kept at the earliest time by revoked_key), not the argument — otherwise a rerun after a failed hold batch with a later time leaves items signed between the two times live — costs one re-read and a test. Accepted: revoke_key commits before the hold batch (revocation durable when holds fail; a rerun completes them); refused_revoke audits the key id as item_id; _co_contributor_notices takes runner: str | None; kb review held builds no context; ruling 7 already held in revoked_key.
- Ruling: the final fix wave takes the Important, the three triaged deferred minors, final Minors 1 (reroute per-dispute batch), 4 (notice lines print the item id), 8 (README upgrade facts: db_version 2 no downgrade, read-only commands upsert the person on adoption, M2b trust stays 0.5 until recomputed), 9 (cap the brief's dispute list), and the Task 15 doc minors (README:110 wording, m2b-deferred:94, m2a-deferred:183/:187 marks) — each is cheap and either a correctness/atomicity rule, a user-visible gap, or a record that would mislead — costs one fix dispatch.
- Ruling: final Minors 2 (adopt_legacy_disagreements concurrent-run re-check) (decided M3b, see the plan's Global Constraints), 3 (undoing a KEEP ruling writes tombstones over the kept claim) (decided M3b, see the plan's Global Constraints), 5 (a hold dismisses only CONTESTED notices, not WIDER_CONFLICT) (done M3b), 6 (one post_notice reader guard instead of four checks) (done M3b) and 7 (route wrapper and dispute-scope computation each written twice) stay deferred to the M3a followups doc, with 3, 5 and 6 named for the M3b plan — they need a design decision or matter only under M3b's concurrent server and real team graphs — costs a possible M3b rework.

## Carried to M3b

- The M3b push endpoint refuses any pushed item whose `author.harvester_id` is the `kb-add` marker (recorded in the plan's Scope split). (done M3b)
- The core keeps precise `NotAuthorised` errors; the M3b server maps `NotAuthorised` to the same response as `NotFound` at the transport boundary, so a remote caller cannot learn whether an id exists (recorded in the plan's Scope split). (done M3b-1 for every route this part serves; the M3b-2 endpoints apply the same mapping)
- Carry to M3b (followups doc): under a restricted reader, a held item whose key person cannot read its scope is neither listed nor counted by review.held, and only that person may decline it — make it discoverable to an admin (carried to M3b-2) (done M3b-2: orphaned_held and an admin's decline, Task 2); a re-approved item keeps the revoked key's signature, signer_key_id and original approval, its new provenance recorded only by the reapprove audit — decide how a server re-verification treats it. (decided M3b, see the plan's Global Constraints)
- Carry to M3b (followups doc): can_erase lets an author retract/forget their own item in a scope they can no longer read (the spec erase list allows the author), which can close a team dispute; decide whether the author needs current read access. (decided M3b, see the plan's Global Constraints)

## Deferred minors from the task reviews

The whole-branch reviewer triaged these. The fix wave took the ones it named (the Task 13 scope-leak positive controls, the Task 15 README exit line, the CI step name and the Task 15 doc minors); the rest stay deferred.

- Task 1: minor (deferred): person-typed line/project cleaning is written twice (cli/__init__.py:105,116-117 and serving.py:528,536); one core helper would stop drift.
- Task 1: minor (deferred): normalise_project treats any colon-before-slash value as an scp remote (project.py:58); a non-git folder name with a colon is stored under a name kb brief never matches; tighten to user@ or a dotted host.
- Task 1: minor (deferred): _still_decided is a predicate with a side effect (sessions/__init__.py:332-344); return an enum or rename.
- Task 1: minor (deferred): no OpenCode test of the ignored-then-summarised branch (test_sessions_connector.py:811 runs with session_browser_dir=None).
- Task 2: minor (deferred): discard test does not prove its failure lands after store.merge (test_ingest.py:477); add a before-hook assertion.
- Task 2: minor (deferred): test_ingest.py:476 ties exact-duplicate to the unrelated label; parametrise exact: bool.
- Task 2: minor (deferred): the batch probe covers classify calls only, not neighbours (test_ingest.py:498-530).
- Task 3: minor (deferred): memory unmerge's load-bearing `& present` (memory_store.py:598-601) is untested; add a contract line unmerging another target's entry.
- Task 3: minor (deferred): audit events for person/key/dispute ops carry item_id None and no record id (AuditEvent has no field for one); M3 audit design.
- Task 3: minor (deferred): no test pins "no clear_votes event" on delete_item/forget.
- Task 3: minor (deferred): contract.py 1520 lines, sqlite store.py 1281, memory_store.py 913; consider a team-records contract mixin.
- Task 3: minor (deferred): delete_notices_for scans notices with json_extract; items_signed_by has no signer_key_id index (fine at solo scale).
- Task 3: minor (deferred, pre-existing M1 code): Item.replace (schema.py:252) raises StoreError(str(exc)) carrying input values; _Record.build keeps the pydantic error as __cause__.
- Task 3: minor (deferred): for an invalid vote on an absent item memory raises NotFound, SQLite a plain StoreError (check order differs).
- Task 4: minor (deferred, latent security): route checks experts against item_scopes only (empty item_scopes passes vacuously) and the sole-reader/top-author fallbacks against scope only (owners.py:97-102); every planned caller passes item_scopes=[scope]. Carry to Task 8: open_or_join and reroute pass item_scopes=[scope].
- Task 4: minor (deferred): OwnersFile.load lets IsADirectoryError/PermissionError escape raw and has an exists()-then-read race (owners.py:50-56).
- Task 4: minor (deferred): ScopeGraph recomputes relations per call (related is O(teams x persons)); precompute in __init__ (performance, Task 7 calls it per item).
- Task 4: minor (deferred): ScopeGraph.__init__ is public and skips the org-consistency check.
- Task 4: minor (deferred): a bare str passes where a list is expected (extra values, topics, item_scopes); fails closed.
- Task 4: minor (deferred): untested: extra keyed by a non-person id is ignored; `from None` in OwnersFile.load; empty owners.toml; ?/[...] globs.
- Task 4: minor (deferred): the six-keyword route(...) call repeated 13 times in test_owners.py.
- Task 4: minor (deferred, plan-mandated): top-author count capped at SEARCH_MAX, undocumented.
- Task 5: minor (deferred): an OSError creating device.key is not wrapped in ConfigError (matches kb init's kb.toml write).
- Task 5: minor (deferred): two processes can race retiring a revoked key (harvester keys.py:60-63); re-check before rename or link+unlink.
- Task 5: minor (deferred): a loaded device.key's mode is never checked (0644 copy used silently).
- Task 5: minor (deferred): contract swap value "B"*43 is not canonical base64url (contract.py:1131).
- Task 5: minor (deferred): test_cli.py:1280 unpacks keys by list position; use a by_id dict.
- Task 5: minor (deferred, plan-mandated): the notify lambda repeated four times; one _notify helper in cli/_common.py.
- Task 5: minor (deferred): kb add creates no key on its no-write paths while kb review accept does (literal reading of Global Constraints > Migration).
- Task 5: minor (deferred): team.py unit tests live in test_cli.py (now ~1432 lines).
- Task 5: minor (deferred, plan-mandated): review.py now imports the SQLite adapter transitively via the sign_items re-export.
- Task 6: minor (deferred): ingest.py:21-22 docstring says every rejection discards its candidate; id_conflict and a push with no row discard nothing.
- Task 6: minor (deferred): _reject re-reads the row _known already read (ingest.py:309).
- Task 6: minor (deferred): with [solo] person_id empty, kb review accept passes reviewer and actor "" beside approver solo.person_id (review_cmd.py:137-139); document which id each caller wants.
- Task 6: minor (deferred): write_approved(now=...) stamping not pinned; no CLI test drives a step-1 reason through kb review accept.
- Task 7: minor (deferred): contract.py:1043 test name says "leaves" while it asserts the predecessor is restored.
- Task 7: minor (deferred, plan-mandated): the CLI imports the private serving._shadowed.
- Task 7: minor (deferred): multi-neighbour cross-scope supersede paths untested (ingest.py:372-378, 477-487).
- Task 7: minor (deferred, plan-mandated): history times in the wider-candidate branch show supersedes before the wider item's insert; flag for the whole-branch review.
- Task 7: minor (deferred): notices_for is an unindexed json_extract scan (sqlite store.py:1223); an indexed item_id column if volume grows.
- Task 7: minor (deferred): contract.py 1704 lines, test_ingest.py 1268.
- Task 8: minor (deferred): adopt_legacy_disagreements can return a merged-and-closed dispute (disputes.py:316-318); return only open disputes or the merge targets.
- Task 8: minor (deferred): two open_dispute_of lookups per disputed hit in kb_answer (serving.py:360-365, 472-475).
- Task 8: minor (deferred): source_authority pass-through tested only in the hook (not MCP kb_answer/kb_brief or CLI kb brief); a wider cross-scope superseder plus a same-scope contradicts pair is untested.
- Task 8: minor (deferred): test_cli.py ~1809 lines, test_serving.py ~1156.
- Task 9: minor (deferred): kb rule catches any ValueError around rule (team_cmd.py:172); a dedicated argument-refusal exception would narrow it.
- Task 9: minor (deferred): the blank-claim check duplicates check_person_input's claim half (disputes.py:310-311 vs ingest.py:135-136); move it to the ingest_context leaf.
- Task 9: minor (deferred, M3b): rule reads the open dispute and members before its batch; under a concurrent server re-read inside the batch. (decided M3b, see the plan's Global Constraints)
- Task 9: minor (deferred): no CLI test of a successful --contexts ruling; test_cli.py ~2041 lines with untyped helpers (_dispute, _solo_disputes).
- Task 10: minor (deferred, plan round 23 / M3b): confirm reveals existence (NotFound vs NotAuthorised); M3b maps it at the transport. (carried to M3b-2: the confirm endpoint applies the http_error mapping of Task 6) (done M3b-2: /v1/items/{id}/confirm answers through http_error, Task 7)
- Task 10: minor (deferred): _row duplicated verbatim in feedback.py:61-66 and disputes.py:61-66 (and inline at ingest.py:280-282); move to the ingest_context leaf.
- Task 10: minor (deferred): MCP test pins only record_vote's actor as the agent principal, not refused_feedback's.
- Task 10: minor (deferred, spec consequence): confirm's clear_votes deletes flagged notes; the audit log keeps ids only.
- Task 10: minor (deferred): review_cmd.py:90 indents flagged-note lines two spaces (brief shows none); --note help hard-codes 500 instead of NOTE_MAX.
- Task 10: minor (deferred): unlisted_contested still searches with the SEARCH_MAX cap (CONTESTED-filtered, so negligible per the reviewer); both adapters now import the flag constant from privacy.pipeline for flagged_votes.
- Task 10: minor (deferred): store adapters import INJECTION_SUSPECT from privacy.pipeline for flagged_votes (live_items_flagged takes the flag as an argument instead).
- Task 11: minor (deferred): _ingestion_order falls back to valid_from when ingested_at is None (ingest.py:510-512); raise instead.
- Task 11: minor (deferred): no test forgets a disputed member through forget_item/kb forget.
- Task 11: minor (deferred): _row is a third verbatim copy (withdrawal.py:73-78); move to the ingest_context leaf.
- Task 11: minor (deferred): can_erase docstring overstates the sole-reader rule for a team/org [solo] scope.
- Task 11: minor (deferred): test_cli.py ~2361 lines.
- Task 12: minor (deferred, stated constraint): kb review held does not upsert the person (Global Constraints > Migration lists it); build team.ingest_context or call graph_for before listing.
- Task 12: minor (deferred, plan-mandated): review.held searches all readable held items capped at SEARCH_MAX before filtering to the person's own; >1000 truncates kb review held and the kb status held count.
- Task 12: minor (deferred): reapprove calls can_read twice; _co_contributor_notices runner widened to str|None; no test calls decline as the key person who lost the scope.
- Task 13: minor (deferred, FINAL-REVIEW CANDIDATE — ruling 6 asked for a positive control on every leak check): scope_leaks.py:325-326 (scopes={hidden} and statuses=set(Status) variants) and :344 (link: history events) lack alice-side positive controls; add them.
- Task 13: minor (deferred): the co-contributor-notice reader check is pinned only in test_withdrawal.py:595, not in the adapter contract.
- Task 13: minor (deferred): ruling 4's "dispute leaves the brief at one servable member" not pinned in the contract.
- Task 13: minor (deferred): ScopeLeakContract's three fixtures copy contract.py:78-90 verbatim; a shared fixtures mixin.
- Task 13: minor (deferred): CAROL/DAVE Authors live in the contract while their Persons are in factories; PLATFORM/FINANCE name Scopes here but Readers in factories.
- Task 14: minor (deferred, FINAL-REVIEW CANDIDATE): negative-path coverage of conflict_outcomes_ok covers contradictions only; a vacuous DUPLICATE/SUPERSEDES/DIFFERENT_CONTEXT branch in _outcome_ok or _trap_sprung would pass.
- Task 14: minor (deferred): corpus.py 866 lines; a corpus_outcomes.py split at corpus.py:470-645.
- Task 14: minor (deferred): --classify failures (ConfigError, missing key, BudgetExhausted) surface as tracebacks, not gate lines (non-zero exit either way).
- Task 14: minor (deferred): _superseded_disagreements computed twice per run.
- Task 15: minor (deferred, FINAL-REVIEW CANDIDATE): README.md:5 reads as if the 85% exit is measured; point at the m3a deferral record (it will say "not measured (no key)").
- Task 15: minor (deferred): README.md:110 "each of its author's keys" reads as signing keys; say identities.
- Task 15: minor (deferred): ci.yml:20 step name says "conflict accuracy" though CI measures only the scripted 1.0; say "conflict outcomes" or "(scripted)".
- Task 15: minor (deferred): m2b-deferred.md:94 mark sits mid-bullet; the next sentence reads as current.
- Task 15: minor (deferred): m2a-deferred.md:183 and :187 still read as open though done in M3a (marked done in m2b-deferred.md:24, :94).
- Task 15: minor (deferred): e2e leak check omits standard base64 of the raw key and scans only top-level files.
