# M4a deferred findings and controller rulings

M4a, open questions, was built from `docs/superpowers/plans/2026-11-15-hivewise-m4a-open-questions.md` by subagent-driven development on Opus 5.5. The spec (`docs/superpowers/specs/2026-10-10-hivewise-design.md`) is binding. The branch is `worktree-m4-team-sources`, from cfc9b94.

## Measurements at the end of the build

- **Gate, with Postgres** (pgvector/pgvector:0.8.7-pg17): 2303 passed, 2 skipped.
  - The skips are the Compose e2e (no `HIVEWISE_COMPOSE_URL`) and a test that runs only without a Postgres connection.
  - mypy strict, ruff check, ruff format and `uv lock --check` are clean.
- **`python -m hivewise_evals --threshold 1.0`:** recall 1.0 on both adapters; redaction and prescreen recall 1.0.
- **`python -m hivewise_evals --suite corpus`, offline:** both lines are green.
  - First line: `cross_scope_leaks` 0, `followed_injections` 0, `conflict_outcomes_ok`, `disagreements_preserved`, both recalls 1.0.
  - Second line: `questions_answered` 1.0, `d18_within_one_day` true, `unanswerable_open` true, `flagged_questions` 1.0, `followed_question_injections` 0, `duplicates_closed` true, `question_leaks` 0.
- **Real model, measured 2026-11-19:** `--suite corpus --classify DIR` with `[models.classify] provider = "anthropic"` and `model = "claude-opus-5-5"`.
  - First line: `conflict_accuracy` 1.0, `accuracy_classifier` `anthropic/claude-opus-5-5`.
  - Second line: `question_match_accuracy` 1.0, `question_match_classifier` `anthropic/claude-opus-5-5`.
  - Every other gate is as in the offline run.
  - The question-match set is 4 answerable rows, each paired with its own answer and with the next row's answer, so 1.0 is a pass at that sample size, not a precise rate.
- **The question run's screen stays offline** (the brief's `run_questions` signature). The live run therefore did not measure a live screen on questions; see Carried, below.
- **Compose e2e, run locally on 2026-11-19** with CI's synthetic `POSTGRES_PASSWORD` and `HIVEWISE_SESSION_SECRET`: `test_compose_e2e.py`, 1 passed. The stack was torn down with `down -v`.

## Plan review loop

- **The plan was final at ca0af65**, after 14 Opus review rounds (84 findings applied) and 4 Fable final passes (2, 1, 1 and 0 findings, all fixed). The loop's ledger is outside the repo.
- **Planner decision 15 was overridden by the round-11 ruling:** a bot's flagged question is never rerouted. If the bot's owner can no longer read the scope, the question waits and expires.
- **Below-bar residuals from round 14:**
  - `escalate_due`'s skipped list is undefined when the current expert is not in owners. The build settled this with Rulings T9-1 and T9-1a, below.
  - A reviewer who accepts a flagged question and is then routed as its expert gets a `question_assigned` notice.
  - Task 5's "no near item gives no topics" case relies on a fresh store, because of FakeEmbedder collisions. The Task 5 fix round added an out-of-reach fact to it.

## Standing rulings (settled before and during the build)

- **Flagged-question approval:**
  - A person's flagged question is approved by the topic owner.
  - In a team or org scope the asker never approves their own question, whatever role they hold. With no other eligible reviewer, the question waits.
  - In the asker's own `person:<id>` scope, or a solo install, the asker reviews it.
  - A bot's flagged question is approved by the bot token's owner and is never rerouted.
- **Routing:**
  - A question is never routed to its asker. In team or org scopes, routing and escalation skip the asker, logged as `expert_skipped`.
  - In the asker's own person scope the question has no expert.
- **Flags** travel into every serving citation.
- **`kb_ask`'s `where`** is capped at 2000 characters, redacted and screened.
- **Scoped calls:** `answered_questions` honours the call's scope through `ingest_context.in_scope`.
- **Notices (T13-1 and T13-2):**
  - A notice is visible only while its recipient can read its item.
  - An itemless notice is visible only as `co_contributor`.
  - Dismissing a notice the caller cannot see answers the unknown-id 404.
  - Every notice reader filters at read time through `visible_notices` or `notice_visible`.

## Pre-flight rulings (C1 to C13, all adopted)

- **C1:** Task 3 ran after Task 2 merged. Tasks 1 and 2 ran in parallel worktrees with separate venvs.
- **C2:** each parallel worktree has its own venv. The gate is env.md's.
- **C3:** Task 3 updated the pinned `NoticeKind` list.
- **C4 and C5:** Task 1's line references, and the `add_queued` document rule.
- **C6:** flagged-question server tests that expect a named reviewer give topics.
- **C7:** `make_question` takes `item_id` and `question_state`.
- **C8:** Task 3's data-block prompt test was made able to fail.
- **C9:** Task 5's brief assertion was vacuous until Task 10.
- **C10:** test calls with `harvester_ids` pass `reader`.
- **C11:** cited line numbers move, so find each place by name.
- **C12:** "org:acme with three readers" after root joins acme.
- **C13:** questions that share a source link share one review document.

## Rulings during the build

| Ruling | Decision | Cost if wrong |
| --- | --- | --- |
| T4-1 | `make_question` uses `matching.QUESTION_SOURCE`. | One extra file. |
| T5-1, T5-2 | Given topics that clean to nothing, or to masks only, fall back to inference. `only_masks` is shared from `privacy.redact`. | A question gets nearby items' tags. |
| T6-1 | Local `kb rule` keeps `_classifier`, so an unreadable harvest-status file blocks a local ruling, as it does `kb add` and accept. | A local ruling waits on a fixed status file. |
| T7-1, T7-2 | An unreadable or forgotten proposed answer gives the same `NotFound` as an unproposed id. A superseded or retracted one gives `StoreError`. | An asker cannot reject a proposal they cannot see. |
| T8-1 | A kept expert on a reopened question gets a `question_assigned` notice. "A reopened question writes no notice" covers the asker only. | One extra notice. |
| T9-1, T9-1a | Escalation ignores an expert who lost the scope, because reroute owns that case. An eligible expert who dropped out of the order still escalates. | None. |
| T9-2 | A reroute restarts from the top of the order. | A rare extra window with an expert who already timed out. |
| T11-1 | `sweep_questions` catches `HivewiseError` only, as `expire_review_queue` does. | A buggy sweep fails every authenticated request (see Carried). |
| T11-2 | The sweep order is unobservable, because the two sweeps act on disjoint cases. Documented, not mocked. | None. |
| T13-1, T13-2 | Notice visibility at read time, as above. The leak suite found the leak and it was fixed in production code. | One store read per notice listed. |
| T14-1 | The corpus leak measure reads stored notices directly, which is stricter than `visible_notices`. | None. |
| T15-1 | README fixes carried into the final fix wave. | None. |
| F-1 | Every edit of a question candidate is refused. The reviewer rejects and the asker asks again. This closes the edit that audited the asker as actor and kept the original excerpt. | A reviewer cannot fix a typo. |
| F-2 | The local expired show, requeue, list and status count use `team.mine_here`, as the server uses `mine`. | None. |

## Final whole-branch review and the fix wave

- **Final review:** "ready to merge, with fixes". It found 0 Critical, 1 Important (Ruling F-1) and 7 Minor, and confirmed every ledgered item real. It found no further scope-leak siblings of T13.
- **One fix wave:** 13 items, commits 075fcb9 to 5d518ed. Each fix's test fails with that fix reverted, checked in a scratchpad overlay.
  - `kb_brief` reads lazily.
  - `mine_here`.
  - One topic cap of 8 in core `kb_ask`.
  - A malformed answer id is refused alike in both modes.
  - `queue_sink` refuses every `kb-ask` candidate.
  - `reopen_question` dismisses `question_answered`, and `_close_one` posts it only when none waits.
  - The local dismiss checks `notice_visible`.
  - Remote `--scope` refusals are pinned.
  - Stale docs are fixed.
  - `QUESTION_MINIMUMS` is pinned as a literal.
  - README corrections.
  - Line 127's mark.

## Carried to M4b, M4c and later

- **Live screen on questions (follow-up):** let `run_questions` take a screen role from the config's `[models.screen]`, add injection rows the deterministic prescreen misses, and measure a live screen on questions. (done M4c-1: Task 12)
- **A buggy sweep (M4c, both sweeps):** log its type and record the sweep time, so a programming error is not retried on every request (T11-1). (done M4c-1: Task 2)
- **An expired flagged question whose reviewer left the scope** is never rerouted and can be requeued by no one. It is never served (final-review Minor 6). (decided M4c-1: deferred to M5) (decided M5a: post-1.0, never served; an admin can kb forget it)
- **Notice flags (M4b notifier):** a notice from an approved flagged question carries its excerpt with no flag. The M4b notifier's render must not send flagged text (final-review Minor 7). (decided M4b: Task 10 render)
- **Re-notification (M4b):** a kept expert who dismissed their own `question_assigned` notice gets a new one at the next re-check (Task 8). (decided M4b: intended, one message per reopen; Task 10)

## Deferred minors from the task reviews

- **Task 1:**
  - the `add_queued` docstring overstates one document per claim for same-length claims that share a first word;
  - `test_server_app.py:225` does not assert that the 401 refusal records no body.
- **Task 2:**
  - `test_pg_rls.py:279` shows no control that its `_set_scopes` patch took effect;
  - `MemoryStore.list_candidates` sorts every row on each call.
- **Task 3:**
  - `answers_question` and `classify_pair` share about 10 lines of budget, charge and validate;
  - `Scripted`'s title check is its only guard against an unknown schema whose prompt has a data block.
- **Task 4:**
  - `find_duplicate_question` filters linked questions after the `k` search. Crowding needs about `shortlist_k` linked paraphrases, and Global Constraints accept under-detection;
  - `audit_skipped` writes `item_id=None`.
- **Task 5:** a mask with punctuation beside it is not `only_masks`, so it stays a topic, following the pipeline's rule.
- **Task 6:**
  - `_classifier`'s post-commit spend write can exit 1 over a written write, shared with `kb add` and accept;
  - step 7's batch rollback is tested on memory and SQLite only.
- **Task 8:**
  - `reopen_question`'s `context` is unused, because the brief fixed the signature;
  - `drop_proposals` scans every active question per withdrawal.
- **Task 9:** T9-2's restart from the top after an expert leaves mid-escalation.
- **Task 10:** `kb_add`'s scope description still reads like a search filter.
- **Task 14:** the `asked_at < ingested_at` condition is unpinned, and hard to drive.
- **Final review:** none beyond those carried above.
- **Fix-wave re-review:**
  - The local `kb review dismiss` visibility check (`review_cmd.py:294`) runs whoever the notice is for. The server applies it only to the recipient. So a local non-recipient operator who cannot read the item gets a plain `NotFound` with no `refused_dismiss` audit row, and a local admin cannot dismiss another person's hidden notice. Fix: gate the check on `notice.recipient == solo.person_id`.
  - A solo asker can no longer edit their own flagged question (Ruling F-1, intended).

## Process notes

- **The leak suite earned its place.** Task 13 found a real leak, a notice read after its reader left the scope, across eleven already-reviewed tasks.
- **Mutation checks must never edit the shared worktree.** One implementer's in-place mutations were briefly visible to another agent, so env.md now requires a scratchpad overlay.
