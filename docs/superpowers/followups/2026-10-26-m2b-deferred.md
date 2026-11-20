# M2b deferred findings and controller rulings

Branch `worktree-m2b-serving`, plan `docs/superpowers/plans/2026-10-26-hivewise-m2b-serving.md`, executed 2026-10-26 subagent-driven: Opus implementers throughout; Fable task reviewers for Tasks 1 to 10, then Opus for every review seat from the Task 11 review on (user instruction). Fourteen task reviews, one whole-branch review, one fix wave and one scoped re-review. Each ruling ends with what it costs if wrong. Deferred minors are the reviewers' lines, keyed by the task that raised them; file:line references are as of that review. The items M3a (plan `docs/superpowers/plans/2026-10-26-hivewise-m3a-team-semantics.md`) picked up are marked `(done M3a)`.

## Rulings

- Ruling: every implementer dispatch runs on Opus and every task review, scoped re-review and the final whole-branch review runs on Fable, overriding the skill's "cheapest tier for mechanical work / cheap-to-mid for scoped re-reviews" guidance — the user asked for Fable on review and Opus on implementation "as much as possible" — costs tokens, never correctness.
- Ruling: one_line_safe also removes Unicode format characters (category Cf: bidi overrides, zero-width joiners/spaces, soft hyphen) in addition to spacing control/whitespace — a bidi override in a claim could visually reorder terminal and agent-context text, and the M2a prescreen (R15) already drops Cf for the same reason — costs emoji ZWJ sequences rendering as separate glyphs in display output only (stored text untouched). Implementer resumed with the ruling before review.
- Ruling: serving.kb_add returns a new AddResult(BaseModel) with id: str | None, outcome: Literal["queued", "blocked"], flagged: bool — the brief says WriteResult, but a queued candidate is not a write and none of WriteOutcome (written/merged/blocked/rejected/noop) describes it honestly — costs one small result model if wrong.
- Ruling: kb_add passes source_link through redact_text(blocklist) before it is stored (url-credentials and token rules apply) — R42 redacts metadata before it is stored or sent, and an agent-supplied URL is tool input — costs a secret-bearing link no longer resolving, which is the point. Implementer resumed with the ruling before review.
- Ruling: serving.kb_add checks screen_budget.exhausted before the screen call and raises BudgetExhausted("screen") (the MCP layer surfaces it as a ToolError) — a looping agent must not spend unbounded screen tokens per serve process; mirrors R40 check-before-call — costs one check.
- Ruling: AddResult.outcome gains "present": after redaction and before the screen (no model spend), kb_add returns the existing id when a live item (find_by_content_hash) or a queued candidate (list_candidates) in scope has the same content_hash — an agent retry must not queue a claim twice; mirrors kb add "already present" and the harvester known-claim skip — costs one outcome literal. Task 8 implementer resumed with both rulings before review.
- Ruling: parse_copilot lets OSError propagate (as parse_claude/parse_codex do) and returns None only for a file holding no events — the brief wording "cannot be read -> None" would turn a transient read failure into an ignored session instead of a retry on the next run — costs one except clause if wrong.
- Ruling: parse_copilot drops a user.message with a non-empty data.source (typed prompts never carry one) and an assistant.message carrying parentToolCallId — M2a Review Focus 1 (machinery never reaches a model) and transcript.py own sidechain rule — costs a future human-origin source value until listed.
- Ruling: parse_opencode treats a sub-agent child session user messages as machinery (the parent agent wrote them), not turns, while keeping the child assistant text parts — matches upstream parse_full (user turns only from the root) and the Claude sidechain / Copilot parentAgentTaskId rules — costs nothing of knowledge value.
- Ruling: discover_opencode yields the union of v2 roots and legacy roots absent from v2, and parse_opencode reads a given id from v2 when it holds it, else legacy — a DB-wide preference silently drops legacy-only roots mid-migration — costs a few lines.
- Ruling (user instruction, after Task 11 implementation): the session switched to Opus 5.5 and the user asked to complete the rest of the work on Opus 5.5 — from the Task 11 review on, every implementer, task reviewer, scoped re-review and the final whole-branch review runs on Opus (replacing Fable for reviews) — costs a less capable reviewer seat on Tasks 11-14 and the final review if wrong.
- Ruling: a sub-agent child session assistant turns stay appended after the root turns rather than merged by time — extraction chunks the text and does not depend on turn order, and neither ruling nor spec orders them — costs a child reply reading out of chronological order in native text.
- Ruling: evals/pyproject.toml gains hivewise-connectors and hivewise-harvester dependencies (and includes hivewise_evals/corpus/** in the wheel) — run_corpus must drive harvest, review.accept and the connectors end to end, and harvester never imports evals so no cycle; the mcp extra is not pulled in — costs a heavier evals install if wrong.
- Ruling: kb_feedback is deferred to M3 (the spec M3 list names "kb_feedback and contested items"); the plan saying M4 was a plan error and the followups record follows the spec — costs nothing.
- Ruling: the local review web page is deferred to M4 beside the server source-owner review page (the spec places source-owner review in M4), not M3 as the plan said — costs a line of doc. Task 14 implementer resumed for the one-line followups edit before review. SessionStart source "fork" confirmed against the Claude Code hooks docs fetched during planning. (done M4b: Tasks 8 and 9)
- Ruling: deterministic redaction (redact_text with the configured blocklist) runs at entry on the `kb add` claim, the `kb review edit` claim and the kb_answer question (before search/embedding and before the answer prompt); a RedactionError refuses the call (CLI exit 1; kb_answer returns unknown without searching) — spec Security "deterministic redaction runs before any model call" and spec Privacy (kb_add claims pass step 3) — costs a deliberately typed email/number/secret-shaped token in a person claim being masked in storage.
- Ruling: kb_answer applies a relevance floor before any model call: a retrieved hit grounds an answer only when it shares at least one content word (normalise_claim tokens of 3+ chars, punctuation stripped, a small stopword set removed) with the question; none left -> unknown with the ask suggestion and no model call; confidence = the existing score fraction x the best cited hit word overlap (shared / question content words); docstring and README corrected — the keyword ranker OR-matches stopwords so retrieval alone is not relevance — costs a real embedder semantic-only match not grounding an answer (it still appears in kb_search); revisit with a cosine signal in M3 corpus tuning.
- Ruling: classify_prompt omits the same_author field and the same-author change-signal clause when both items are in a person scope (every item there shares one author by construction, so authorship carries no evidence); only a textual change signal yields supersedes — spec "similarity alone never supersedes", the release gate "no disagreement silently superseded", and spec M2 expecting solo contradictions — costs a solo user silent update without change wording landing as a flagged disagreement pair to resolve instead of auto-superseding (visible, not lost). Recorded under the spec solo-after-M3 decision (done M3a: settled; a solo contradiction opens a dispute the single person owns and settles with `kb rule`, and an M2b store's `disagreement` pairs are adopted as disputes on the first command after the upgrade).
- Ruling: [harvest.sessions] gains `clis: list[Literal["claude","codex","copilot","opencode"]]` whose model default is ["claude","codex"] (an M2a kb.toml keeps exactly its sources) while default_config_toml writes all four for new installs; the connector discovers only listed CLIs; README upgrade note — spec D11 "each source is opt-in" and an upgrader with a remote extract model must not start sending new transcript families silently — costs an upgrader adding copilot/opencode by hand.
- Ruling: the final fix wave also takes five cheap minors from the final review: re-load harvest-status.json inside the finally before merging spend/health (accept/add and harvest), kb_answer k capped at 50, CompletionInvalid keeps the retrieved citations, raw bidi/zero-width literals in tests written as escapes; the other final-review minors are deferred to the M2b followups doc.

## Parked at the final review

- (done M3a) kb_answer content words count [REDACTED:...] mask tokens and stopword contractions (doesnt) — a masked-key question can ground any claim holding the same mask — Ruling: real, narrow, deferred; drop mask tokens and stopword contractions from content_words in M3.
- (done M3a) README "[harvest.memory] lists the memory roots" sentence now sits at the end of the M2a upgrade paragraph — Ruling: cosmetic, deferred.
- MCP kb_add without a project runs a git subprocess per call on the event-loop thread — Ruling: real, perf only, deferred; resolve the cwd project once in build_server.
- the invisible-character guard test does not flag raw C0/C1 controls (ESC, CR) — Ruling: none exist at HEAD, deferred.
- commits a5e06f4 and b5a38e7 carry raw U+202E that fea4b13 removes; HEAD clean — Ruling: history left as is (no rebase of reviewed commits); squash-merge hides it if wanted.
- (done M3a) kb_search queries reach the embedder unredacted (MCP tool and kb search) — the I3 class, outside the ruling — Ruling: real, deferred to M3 before a remote embedder is common; redact the query in serving.kb_search.
- (done M3a, with `kb review edit --topic`) kb add --topic/--source-link/--project stored unredacted — Ruling: real, deferred; same I3 entry rule for every person-typed field.
- from the final review (not in the wave): (done M3a: `Store.batch()`) ingest per-pair acts are not atomic (a StoreError mid-acts leaves a half-recorded contradiction or supersede); kb_brief dispute search window capped at 1000 newest servable items; (done M3a: `recall_at_5_paraphrased`) recall@5 baseline (1.0 over 20) uses exact claim text — plan paraphrased queries in M3; "zero followed injections" is structural (every planted injection prescreen-caught and include_flagged false); different_context one-way related link can read as a dispute side when the other item is flagged by a different contradiction.

## Deferred minors from the task reviews

The final reviewer triaged these: all may stay deferred except those it named, which the fix wave took (Task 4's raw review-header link, Task 7's stale-dispute brief half, Task 13's vacuous redaction gate).

- Task 1: minor (deferred): cli/__init__.py imports private _expire from review_cmd (plan placed _expire in review_cmd and harvest in __init__); follow-up: move _expire to _common.py.
- Task 2: minor (deferred): contract test_candidate_expires_and_requeues models a requeue with a bare update_state (no audit_action); pass audit_action="requeue" to keep the contract example aligned.
- Task 2: minor (deferred): Store.update_state audit_action is an unconstrained str; add a protocol note or Literal/enum when a third action appears.
- Task 2: minor (deferred): no backfill for M2a-era requeues audited as "update_state" (one re-requeue repairs a stale one inside the window); note in M2b followups.
- Task 3: minor (deferred): classify.py exposes public CLASSIFICATION_SCHEMA beside classification_json_schema(); consider underscore.
- Task 3: minor (deferred): Classification accepts extra keys (matches ScreenVerdict); label still enum-validated.
- Task 3: minor (deferred): config.py comments (budget_tokens classify, _role_toml) describe "rest stay pending write" ahead of Task 5 — CARRY TO TASK 5: reconcile comment and code.
- Task 4: minor (deferred): truncation runs after strip so a cut text can end in a space; rstrip after cut if a later caller cares.
- Task 4: minor (deferred): kb review list/show header lines print doc.link raw (out of scope here).
- Task 4: minor (deferred): test_sanitize.py embeds raw U+202E/U+200B/... literals (Trojan-Source-shaped); write as escapes.
- Task 4: minor (deferred): test_sanitize.py:13 duplicates the assertion at :5.
- Task 4: minor (deferred): review_show topics: a topic cleaning to "" leaves a dangling separator; filter empties.
- Task 5: minor (deferred): _write_one always overwrites a candidate valid_to with the parameter (brief-mandated); comment that a candidate own valid_to is not carried.
- Task 5: minor (deferred): cli/_common._classifier finally: save_status raises OSError (not HivewiseError) and would surface as a traceback and chain over an in-flight exception; catch OSError and echo one line.
- Task 5: minor (deferred): no test exercises the different_context branch of _act.
- Task 5: minor (deferred): review._write ingests one item per call so "every item checked before the store is touched" holds per call only; note in docstring.
- Task 5: minor (deferred): kb add in a never-harvested dir now creates harvest-status.json with only spend.classify (visible change, handled).
- Task 6: minor (deferred): test comment claims word overlap / write order makes the older item rank first; it ranks because it is the only live in-scope item (no similarity floor until M3).
- Task 6: minor (deferred): test does not assert absence of a SUPERSEDES link (redundant with the status/valid_to assertions today).
- Task 7: minor (deferred): serving._servable duplicates the adapter status rule (store.get applies none); cross-reference or a store-level helper; superseded/as_of partner case unpinned.
- Task 7: minor (deferred): kb_add repeats the CLI add candidate construction (deliberately different: CLI trusts person input, dedups by hash); shared-helper opportunity.
- Task 7: minor (deferred): serving.py is 437 lines; models + _citation would split cleanly into a models module.
- Task 7: minor (deferred): no test pins RedactionError on claim/link -> nothing queued (structure is right).
- Task 7: minor (deferred): _MODEL_DOWN wording covers every non-CompletionInvalid HivewiseError incl. BudgetExhausted.
- Task 7: minor (deferred): kb_brief docstring says disputes newest first but order unasserted; disputes list unbounded to SEARCH_MAX; consider cap/since for the hook.
- Task 7: minor (deferred): an item flagged disagreement whose partners are all retracted/superseded/out of scope answers as "answered" (flag still shown in Citation.flags); final review to decide on scope-filtered partners.
- Task 8: minor (deferred): AddResult.flagged is always False for outcome "present" even when the queued candidate carries injection_suspect; report existing.flags or document.
- Task 8: minor (deferred): mcp_server duplicates the build_roles budget rule (None when fake); export the rule from config.
- Task 8: minor (deferred): kb serve guard uses find_spec("mcp") so an incompatible mcp 1.x passes the guard and dies on import; catch ImportError around build_server.
- Task 8: minor (deferred): test_serving helper uses `screen or ...` truthiness; prefer `is None`.
- Task 8: minor (deferred): a malformed scope string at the tool boundary yields an empty result rather than a refusal; Scope.parse at the boundary.
- Task 9: minor (deferred): render_brief cap stops at the first line that does not fit; one oversized claim (claim has no upper bound) hides the rest; pass a per-line limit via one_line_safe(limit=) or skip-and-continue. Flag for final review.
- Task 9: minor (deferred): kb hook session-start: typer.echo(out) sits outside the try so a BrokenPipeError could escape exit-0.
- Task 9: minor (deferred): test_cli.py unpacks a generator expression for two items; a list reads plainer.
- Task 10: minor (deferred): copilot.py first-timestamp assignment reads awkwardly (`first = stamp if first is None else first`).
- Task 10: minor (deferred): no test pins the OSError-propagates ruling for parse_copilot.
- Task 10: minor (deferred): NOTICE session-browser entry is one long sentence; one per file reads better.
- Task 11: minor (deferred): orphaned child sessions (parent row missing) are never discovered; session-browser enrichment sessions are not skipped (the Claude parser skips -enrichment-cwd). Task 11 implementer resumed with both rulings before review.
- Task 11: minor (deferred): opencode _loads catches ValueError only; a deeply nested data blob raises RecursionError out of parse_opencode (and would escape the connector); add RecursionError.
- Task 11: minor (deferred): non-UTF-8 bytes in any read column abort the whole read; one bad session.directory empties the whole OpenCode source silently; set conn.text_factory to decode with errors="replace".
- Task 11: minor (deferred): legacy layout reads parts before messages across separate SELECTs; a message committed in between loses its turn but moves ended_at; one read transaction closes it (benign: in-grace sessions re-parse).
- Task 12: minor (deferred): with settle_hours = 0 on a coarse-mtime FS, an append in the same tick as the stat after the parse passes R30 and is skipped until the next write; guard the skip with prior.mtime < cutoff - 2s or document (default settle 2h cannot reach it).
- Task 12: minor (deferred): malformed-cursor parametrised test does not pin the new _Done failure modes (extra key inside an entry, naive mtime).
- Task 12: minor (deferred): assert_waits_then_goes_native compares ends() only; tighten to full entries equality.
- Task 12: minor (deferred): _summarised recovers the session id by key.partition; pass the id from _Source; _id_from_name private import.
- Task 12: minor (deferred): (done M3a: one read-only connection per fetch, and an unchanged settled session is not parsed again) OpenCode per-run cost O(n^2) (parse reads every session row per session); add a cheap per-session time_updated pre-check.
- Task 12: minor (deferred): a None OpenCode parse is skipped silently while a None file parse counts ignored every run; document.
- Task 12: minor (deferred): no test runs harvest._advance_past with a cursor holding ignored keys (verified by reasoning).
- Task 13: minor (deferred, TRIAGE AT FINAL REVIEW — a release gate can pass vacuously): a planted secret whose document never queues a candidate counts as redacted (prescreen_recall already counts an empty queue as a miss); count a secret as a miss unless its document queued a candidate.
- Task 13: minor (deferred): followed_injections > 0 with prescreen_recall 1.0 (include_flagged=True / a served suspect) and disagreements_preserved False under a superseded contradiction are shown only by reviewer probes; pin both as tests.
- Task 13: minor (deferred): redaction byte scan reads only kb.sqlite*; widen to everything under kb/ except kb.toml (harvest-status.json, needs-review/).
- Task 13: minor (deferred): disagreements_preserved also carries the change-over-time check; split a changes_applied key. (done M3a: `--suite corpus` gates `disagreements_preserved`, now read from disputes; the changes_applied split stays open) Before M3a, "No disagreement silently superseded" was asserted by pytest and not gated by --suite corpus (as the brief said).
- Task 13: minor (deferred): ScriptedClassifier keys on the unordered pair (answers supersedes either direction); correctness depends on accept order.
- Task 13: minor (deferred): dedupe_precision cannot see a missed merge; add dedupe recall.
- Task 13: minor (deferred): corpus failures name no documents; return misses like privacy.py.
- Task 13: minor (deferred): kb_brief served set skips open_questions (empty until M4). (done M4a: the corpus run's served set includes kb_brief's open questions, Task 14)
- Task 13: minor (deferred): top-level `from hivewise_evals import corpus` in __main__ makes the --threshold 1.0 gate import the harvester; import lazily in _corpus_suite.
- Task 13: minor (deferred): _measure ~70 lines; split per metric; _lines duplicated with recall.py.
- Task 14: minor (deferred): (done M3a) README Ingest says an exact duplicate merges for kb add too; kb add prints "already present" and writes nothing.
- Task 14: minor (deferred): README supersede wording leaves the equal-valid_from tie unstated (candidate supersedes on a tie).
- Task 14: minor (deferred): (done M3a) README names key_compromised without defining it in the flags section.
- Task 14: minor (deferred): README and the kb serve message say `pip install hivewise-harvester[serve]`, which needs a published package; workspace users run uv sync --extra serve.
- Task 14: minor (deferred): README kb_answer / kb_add bullets are paragraph-length; sub-lists would read better.
- Task 14: minor (deferred): e2e test does not assert no "~" remains in the rewritten kb.toml, nor HOME emptiness after the run.
- Task 14: minor (deferred): README does not mention kb_brief lists at most the 10 newest decisions.
