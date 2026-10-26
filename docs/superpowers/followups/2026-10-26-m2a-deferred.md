# M2a deferred findings and controller rulings

Branch `worktree-m2a-harvest-loop`, plan `docs/superpowers/plans/2026-10-24-hivewise-m2a-harvest-loop.md`, executed 2026-10-25/26 subagent-driven (Opus implementers and reviewers, Fable 5.1 controller): fourteen task reviews, one whole-branch review and one fix wave. Each ruling ends with what it costs if wrong. Deferred minors are the reviewers' lines verbatim, keyed by the task that raised them; file:line references are as of that review.

## Rulings (R1 to R47)

- Ruling R1: expire_candidates is wired into `kb harvest` in Task 13, not Task 12 — Task 13 creates the function and already edits cli.py — costs nothing if wrong (one call moved).
- Ruling R2: Task 5's `test_rules_mask_their_shapes` is written as two asserts, `gone not in out.text` and `out.counts.get(label, 0) >= 1`; rule patterns are adapted from session-browser so the pinned synthetic shapes match (for example a shorter github-token body) — the plan's `and/or` form passes whenever the label is counted even if the secret survives — if wrong, one test is stricter than intended.
- Ruling R3: Task 8 run_document applies clean_text then chunk_text(max_chars=config.chunk_chars) before the per-chunk redact → screen → extract loop — Review Focus 1 requires the filter before chunking and Task 6 produces nothing else that would call it — if wrong, filter runs in the wrong layer and is easy to move.
- Ruling R4: OfflineCompleter answers an "Extraction" schema with `{"items": [item]}` — Task 7 validates the completion as Extraction whose only field is items — if wrong, one dict shape changes.
- Ruling R5: _tx() wraps the BEGIN IMMEDIATE OperationalError as StoreError("knowledge base is busy: <ExcType>") even though the brief gives _tx()'s body verbatim — the spec's error-handling rule (adapter errors surface as StoreError, typed, no bodies) outranks the plan's code block, and the brief's own constraint asked what a caller sees when the wait expires — if wrong, one except clause is removed.
- Ruling R6: data_block replaces every line whose stripped text equals DATA_OPEN or DATA_CLOSE with the literal `[delimiter omitted]` before wrapping, so a source document can never close or reopen the data block; data_payload keeps whole-line matching — the plan gives data_block's body verbatim but the "text is data" constraint is unmeetable without it — if wrong, a one-line substitution is removed.
- Ruling R7: memory eligibility and ordering use the change time max(st_mtime, st_ctime) instead of st_mtime; the cursor keeps the plan's {"mtime","paths"} shape but the stored value is that change time, documented in the module and cursor docstrings; captured_at stays the real mtime — ctime moves on create, rename and chmod, so moved and restored files are served while Task 12's content-hash dedup absorbs any re-serve — if wrong, re-harvests after chmod cost a dedup lookup each; a root added to an existing cursor still skips its backlog (documented, deferred to followups).
- Ruling R8: the memory cursor gains an optional "retry": [abs paths] list; a file whose stat or read raises OSError is appended there instead of being passed over; each fetch_since retries those paths first regardless of change time and drops a path once it is served or no longer exists — the plan's two-field cursor cannot meet the no-skip constraint otherwise — if wrong, a tiny list of permanently unreadable paths rides along in the cursor.
- Ruling R9: high-entropy fires when H >= 0.85 * log2(min(len, A)) with A = 16 for pure-hex tokens and 62 otherwise, keeping the ULID/UUID/40-64-hex skips; fixture high-entropy rows are random tokens (generated once, literal values committed), not all-distinct strings — the plan's fixed 4.5 cannot be reached by tokens shorter than 23 characters or by any hex — if wrong, mixed alphanumerics of 20+ characters are over-masked.
- Ruling R10: an unbroken digit run with no separator is a phone only when preceded by `+` or starting with `0`; separated candidates keep the 10-15 digit rule — epochs, byte counts, account ids and order numbers are knowledge content — if wrong, unseparated US-style numbers in prose survive.
- Ruling R11: assigned-hex skips a value of exactly 40 or 64 hex characters when the assigned name is sha, sha1, sha256, commit, digest, rev, ref, hash or image — commit SHAs are pinned as content that must survive — if wrong, a 64-hex secret stored under one of those names survives.
- Ruling R12: new keep-prefix rule `basic-auth` for `-u`/`--user` `name:password` in curl-style commands, placed after `url-credentials` — the brief requires curl contexts in the fixture and this is the common shape — if wrong, one extra rule.
- Ruling R13: `iban` accepts optional single spaces between 4-character groups, `private-key-block` ends at the END line or end of text, `export NAME=` values are masked only when credential-like (16+ chars, letter and digit, no `/`, `$` or `~`) — amendments to plan-pinned patterns in favour of recall and content preservation — if wrong, each is one pattern edit.
- Ruling R14: clean_text also omits a fenced block whose inner text exceeds 4000 characters, and any single line longer than 4000 characters; omits a run of 4 or more consecutive lines each made entirely of 40+ characters from [A-Za-z0-9+/=_-]; the single-line base64 class gains `-_` — Review Focus 1 is unmeetable with line-count and single-line rules — if wrong, one long prose paragraph on a single line is lost per document.
- Ruling R15: prescreen normalises before matching (NFKC, drop Unicode format characters, map curly apostrophes to ', collapse whitespace runs to one space); the pinned patterns stay as written; `ai-address` gains `\b` after its verb group — the brief's literal single spaces make hard-wrapped notes the normal miss — if wrong, a benign phrase that only matches after normalisation is flagged for review.
- Ruling R16: Task 10's render_turns labels turns `User:` and `Agent:` (not `Assistant:`) — "Assistant: Run the tests" matches the plan-pinned ai-address pattern after R15 whitespace collapsing, which would flag most native-mode chunks as injection-suspect — if wrong, one label string changes in render_turns and its tests.
- Ruling R17: model_redact takes only claim and excerpt text from the model's answer, and only when each equals the original with `[REDACTED:personal]` masks treated as wildcards; every other field comes from the original item; any other difference or reorder gives verified=False with the originals — the brief's "verified=True with the model's items" lets a redact-pass injection rewrite stored facts and flags — if wrong, a legitimate rewording by the redact model is rejected as unverified (flagged, not lost).
- Ruling R18 (amends the retry-line ruling): the retry line is built from exc.errors(include_input=False, include_url=False) as `loc: type` pairs (loc restricted to known field names and integer indexes, never msg), joined by "; ", truncated to 300 chars — the first line of the pydantic message names no field, so the retry was blind — if wrong, one string format.
- Ruling R19: TokenBudget gains an `exhausted` property (limit is not None and spent >= limit); model_redact returns unverified without a call when the budget is exhausted — the redact budget otherwise limits nothing — if wrong, one property.
- Ruling R20 (amends the truncation ruling): truncation cuts back to the last whitespace at or before max_document_chars, falling back to a hard cut only when there is none — a hard cut inside a secret leaves an unmaskable prefix — if wrong, up to one token less of text is kept.
- Ruling R21 (for the final fix wave, touches Task 6's filter.py): oversized-paragraph cuts and truncation prefer the last line break at or before the limit, then the last whitespace, then a hard cut — a cut between the space-separated groups of a phone, card or IBAN leaves unmasked partial numbers on both sides of every chunk boundary today — if wrong, chunks pack slightly less text.
- Ruling R22: kb add calls tombstoned() before put_candidate and exits 2 without writing anything (write_approved keeps its own check for the review path, where the candidate already exists) — the old behaviour wrote nothing for a forgotten claim and the WAL should not hold it either — if wrong, one extra hash lookup per add.
- Ruling R23: a REJECTED insert outcome also discards the candidate (after recording the WriteResult), so it never shows as pending write — an id conflict cannot resolve by retrying — if wrong, a transient rejection loses the candidate (the reason is in the result and audit).
- Ruling R24: a Claude user record with isCompactSummary true is not a user turn — compaction summaries are model-written and quote tool output — if wrong, a summary turn is lost from native mode (facets mode is unaffected).
- Ruling R25: the Claude user-turn filter drops tagged blocks through their closing tag, not line by line: <bash-stdout>, <bash-stderr>, <bash-input>, <system-reminder>, <task-notification>, <local-command-stdout>, <local-command-stderr>, <command-name>, <command-message>, <command-args>; an unclosed block runs to the end of the record; <task-notification> joins the prefix list — multi-line shell output and harness notifications otherwise reach the pipeline (Review Focus 1) — if wrong, a user turn that quotes such a tag loses the quoted part.
- Ruling R26: an assistant record whose message.model is "<synthetic>" or whose isApiErrorMessage is true produces no turn — these are harness notices, not model prose — if wrong, a synthetic notice is missing from native text (nothing of knowledge value).
- Ruling R27: a Claude user record whose `origin` is a dict with `kind` other than "human" is not a user turn (absent origin stays eligible) — 805 real human turns carry origin.kind human, task-notification records are harness output — if wrong, a future human-origin kind is dropped until the list is updated.
- Ruling R28: discover_claude and discover_codex skip symlinks, as upstream does — 3 of 191 real files are symlinks that would harvest a session twice — if wrong, a symlinked-only session is missed.
- Ruling R29: a facet whose enriched_at is earlier than the transcript's ended_at is treated as missing (waiting within grace, then native) — session-browser enriches after a session ends, so an older facet means the session was resumed since — if wrong, a facet enriched before the last record's timestamp is bypassed and the session is harvested natively once.
- Ruling R30: transcripts newer than the settle window are counted in FetchResult.waiting — kb status should show sessions that are pending, not hide them — if wrong, the waiting count is higher than the brief's.
- Ruling R31 (amends R29): when a facet's enriched_at is None, the facet file's mtime (UTC) stands in as the enrichment time for the staleness comparison and for captured_at — a facet file is rewritten when session-browser re-enriches — if wrong, a hand-edited facet looks fresher than it is.
- Ruling R32: a facet whose rendered text is blank is treated as absent (waits within grace, then native) — an empty facet otherwise marks the session done with no content and the native turns are lost — if wrong, an intentionally empty summary falls back to native once.
- Ruling R33: harvest skips (and counts as skipped_known) a candidate whose claim is tombstoned, reusing ingest.tombstoned; a candidate discarded in review and refetched after a stop is re-queued, by design — `kb forget` is the durable "never again", review rejection is per candidate — if wrong, a rejected claim reappears once after an interrupted run.
- Ruling R34: pause and stop reasons share one format `<kind>:<detail>` with no space: budget:extract, model:HivewiseError, cursor:ValidationError, source:PermissionError, source:cursor-did-not-move — Task 14 prints these — if wrong, a string format.
- Ruling R35: build_connectors keeps a memory root unchanged when it ends in `.md`, otherwise appends `/*.md` — a root copied from the connector's docstring would silently match nothing — if wrong, one branch.
- Ruling R36: a candidate's age for expiry is measured from its most recent requeue (latest update_state audit event) when one exists, else from its ULID creation time — otherwise `kb review requeue` is undone by the next `kb review list` — if wrong, a requeued candidate lives one more window.
- Ruling R37: `kb review list` prints, after the `expired documents: N (...)` line, one header line per expired document in the same format indented two spaces; `kb review show TARGET` resolves against expired documents when the target is not in the live queue; `--json` output is unchanged — the spec says requeue brings an expired document back, which needs a visible key — if wrong, two extra output lines.
- Ruling R38: `kb harvest --dry-run` does not expire candidates (a dry run writes nothing) — accepts the implementer's deviation from R1 — if wrong, one condition.
- Ruling R39: Task 14 adds `assert store.find_by_content_hash(a.content_hash, "team:finance") == []` to the contract test (another task's file) and marks the followup plainly done — one line closes the finding the doc claims closed — if wrong, one assertion.
- Ruling R40 (C1): a document that starts with a role's budget not exhausted runs to completion (overspend bounded by one document) and budgets are checked between documents; the screen default budget rises to 200000; roles with provider "fake" get an unlimited budget with spend still counted — a daily run must always make progress — if wrong, one run can overspend by at most one document.
- Ruling R21 amended (C2): the shared cut helper prefers the last line break at or before the limit, else the last whitespace not inside a card/phone/IBAN candidate match (patterns exported from redact.py), else a hard cut; truncation uses the same helper.
- Ruling R41 (I1): a 2xx answer that is not a JSON object, has finish_reason "length", or an HTTP 400/413/422 raises CompletionInvalid(HivewiseError) carrying usage; extract/screen/redact charge that usage then treat it as an invalid answer (retry once -> needs-review; unparseable-verdict; unverified); usage estimated when both counts are 0; model_redact runs in batches of at most 8 items — an answer is not an outage — if wrong, a transient server fault is retried instead of pausing.
- Ruling R42 (I2): run_document redacts link, project and participants with the blocklist before building the extract prompt, dropping a line on RedactionError; the prompt sends the document kind and document_key instead of the filesystem link; the candidate's project is the redacted value; normalise_remote fallbacks strip user info — Deterministic before model applies to metadata too — if wrong, the model loses the link line.
- Ruling R43 (I3): kb review show prints, under each item, its source excerpt, topics, project and valid_from — the spec says excerpts are shown in review — if wrong, four extra lines per item.
- Ruling R44 (I4): the screen prompt states the record is a person's own conversation with their assistant (User:/Agent: turns) or their notes, that requests to that assistant are expected and not injection, and flags only text aimed at a later reader or the knowledge base, instruction overrides, exfiltration, or impersonated system/tool messages — otherwise every native chunk is suspect — if wrong, a real screen model under-flags until the M2b corpus measures it.
- Ruling R45 (I5): FetchResult and SourceHealth gain `ignored: int` (sessions seen but not harvestable, e.g. no typed prompt) and kb harvest / kb status print it — 82% of local sessions vanish silently otherwise — if wrong, one more counter.
- Ruling R46 (104): memory change time is `ctime if mtime > now else max(mtime, ctime)` — a future mtime pinned the cursor in the future — if wrong, a file with a legitimately future mtime is ordered by ctime.
- Ruling R47 (C1 residual): when a run stops at document k > 0 of a batch, the harvester refetches that connector with limit=k from the same cursor and, if the returned document links equal the first k links of the batch, stores that FetchResult's next_cursor — the batch cursor otherwise makes every partial stop a replay — if wrong, one extra fetch per stopped run and, on a mismatch, today's replay behaviour.

## Parked at the final review

- (done M2b) README.md:18 does not mention the new excerpt/topics/project/valid_from lines of kb review show — Ruling: real, cosmetic, deferred to M2b docs pass.
- (done M2b) kb review show prints excerpts, topics and project raw (a model-written line break or escape reaches the terminal; the claim line always did) — Ruling: real, deferred; sanitise all item lines together in M2b.
- R47 link-equality refetch has a theoretical race (edit of document k-1 plus deletions after it in one run) — Ruling: theoretical, deferred.
- assigned secrets on one long line can still split at a whitespace cut for chunk_chars below 4000 (pre-existing; unreachable at the default 6000 because lines over 4000 are omitted) — Ruling: deferred; add assigned-secret spans to the cutter in M2b.
- a phone wrapped across an omitted 4000+ line leaves its tail unmasked (pre-existing) — deferred.
- under R41 a server that rejects every request with 400 is treated as invalid answers, not an outage; budgets bound the damage — deferred; revisit with the first real provider.
- R46 serves a future-mtime file once more when the clock passes it (dedup absorbs) — deferred.
- harvest.py:241-247 an exception inside the finally would hide the original — deferred.

## Deferred minors

Items marked "M2b" or "before M2b" are first picks for the M2b plan. The final reviewer's M2b first picks: (done M2b) a dedicated requeue audit action (Task 13), (done M2b) facets mode for SDK-prompt sessions (Task 11), (done M2b) a golden corpus with a model-screen false-positive metric, (done M2b) incremental harvest of resumed sessions, (done M2b) `kb_brief` excluding injection_suspect items, (partly done M2b, see below) shortlist dedupe for re-served memory files, and (done M2b) the `cli.py` split as the first M2b commit.

- minor (deferred): contract test_find_by_content_hash does not pin ascending-id order, CONTESTED/DISPUTED inclusion, or candidate exclusion (contract.py:271-281).
- minor (deferred): test_item_rejects_a_wrong_content_hash_on_input lacks match= on the message (test_schema.py:375-379).
- minor (deferred): round-trip test only uses default make_item(); flags/links/valid_to never round-tripped (test_schema.py:369-372).
- minor (deferred): adapters/sqlite/tests/test_sqlite_store.py:41 now duplicates the contract test.
- minor (deferred): put_candidate/edit_candidate embed before any existence check, so a refused call costs an embedding and an embedder outage masks CandidateError/NotFound (store.py:278, :296-304).
- minor (deferred): edit_candidate argument-only checks (id mismatch, approval set) run after the embed, inside the lock (store.py:301-304).
- minor (deferred): _tx() commit sits outside the try; a failing COMMIT leaves the transaction open (store.py:132).
- minor (deferred): apply_migrations rolls back only on sqlite3.Error, not BaseException (connection.py:87).
- minor (deferred): concurrent first creation of a brand-new KB can raise a raw IntegrityError from ensure_meta (connection.py:99, :122); pre-existing.
- minor (deferred): concurrency test cannot tell whose row survived (test_sqlite_store.py:134); test hygiene: second store never closed, function-level imports (test_sqlite_store.py:99-104).
- minor (deferred): race-path fallback keys precomputed vectors by id; a same-id different-claim pair in one batch plus a concurrent forget can store the wrong vector silently (store.py:373, docstring :390-391). Fix: key vectors by claim text or re-embed when first.created[k] != item.
- minor (deferred): R5 wrap labels every OperationalError at BEGIN "busy"; narrow on `exc.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY` and raise a second SQL-free StoreError for the rest; update store.py:38-45 docstring.
- minor (deferred): M1 OpenAICompatibleEmbedder raises transport errors `from exc`; a logged traceback could print an httpx cause that quotes the auth header; the new completer uses `from None` (implementer note).
- minor (deferred): OfflineCompleter "first sentence" partitions the whole payload on ". " so a claim can span lines (models.py:118-121); fix: first non-empty line, then partition.
- minor (deferred): usage {} or missing prompt_tokens yields Usage(0,0) and a free call (models.py:275-283); estimate when both counts are 0.
- minor (deferred): Usage validation failure chained from exc can carry server text into a traceback (models.py:276-279).
- minor (deferred): R6 neutralisation splits on newline only; CR / NEL / VT / FF separated delimiters survive (models.py:30); check line.splitlines() pieces.
- minor (deferred): PrivacyConfig.blocklist accepts empty/whitespace entries (config.py:98); constrain min_length=1 strip_whitespace.
- minor (deferred): limit=0 budget still allows one call before BudgetExhausted; untested/undocumented (models.py:171-178).
- minor (deferred): malformed cursor raises pydantic ValidationError from fetch_since with no test or named exception (agent_memory.py:51); Task 12 must treat it as a source failure.
- minor (deferred): a non-UTF-8 path produces a cursor the connector cannot read back (agent_memory.py:83-85); skip paths whose encode() fails.
- minor (deferred): normalise_remote fallback branches return the raw URL with credentials for malformed URLs (project.py:33, :38); strip user info first.
- minor (deferred): /srv/git/repo.git and file:///srv/git/repo.git give different project ids (project.py:42).
- minor (deferred): a second edit within one filesystem timestamp tick to an already-served file is lost (no settle window for memory; forward note).
- minor (deferred): test_project.py:70-71 missing-git case cannot distinguish git absent from no origin; skip test does not assert next_cursor (test_agent_memory.py:144-158).
- minor (deferred): a transient stat failure re-serves an already-harvested unchanged file once (agent_memory.py:143-145, :87); at-least-once, absorbed by Task 12 dedup; docstring :58 says "once per change".
- minor (deferred): a file with a future mtime pins the memory cursor in the future under max(mtime, ctime) (agent_memory.py:148); ctime alone would avoid it but breaks utime-driven ordering tests; rule at final review.
- minor (deferred): lookahead at redact.py:117 lets a value tail after a leading vendor mask survive (upstream masked it).
- minor (deferred): 4-part version numbers masked as ipv4 (redact.py:136).
- minor (deferred): the word after `token:` / `Authorization:` in prose is masked (upstream rules).
- minor (deferred): SSH git remotes masked as email (brief-pinned pattern).
- minor (deferred): DB_PASS / MYSQL_PWD not in the assigned-secret name list.
- minor (deferred): a bare str blocklist is iterated per character (redact.py:250); reject str.
- minor (deferred): re cannot time out; worst growth quadratic (email local part, assigned-secret, jwt, private-key-block); 80 ms at 6000 chars per implementer; cap length if chunk size grows.
- minor (deferred): idempotence fails on some digit-group sequences after partial masks (3/3000 fuzz, over-masking only); docstring promises the property.
- minor (deferred): R9 masks uppercase snake-case config tokens such as RETRY_BACKOFF_MS=2500 (safe side).
- minor (deferred): basic-auth uid:gid guard spares numeric passwords (redact.py:118).
- minor (deferred): French phone formats (five 2-digit groups) never match the brief-pinned candidate; lowercase or dash-grouped IBANs not matched.
- minor (deferred): `key-<hex>` shapes are never caught by R9 (prefix raises A to 62 while the body is hex); gap in the ruling.
- minor (deferred): left-first card walk can accept a chance-Luhn window starting in a leading digit group, leaving up to 8 card digits visible.
- minor (deferred): `=` as a part separator lets `<lower>_<lower>=<≤8 lowercase-alnum>` (invite/reset codes) escape high-entropy (redact.py:183, :251).
- minor (deferred): slug "word" accepts all-uppercase and all-digit parts up to 12 chars (redact.py:246-247).
- minor (deferred): basic-auth with `@` matches rsync/git `-u user@host:path` and masks the path (over-masking only).
- minor (deferred): `export GITHUB_SHA=<40-hex>` is masked by the R13 export branch before assigned-hex's allowlist applies (over-masking only).
- minor (deferred): redact.py is 438 lines; consider splitting validators/finders from rules at the final review.
- minor (deferred): BEGIN/END span unbounded; a stray BEGIN and a distant END make the whole document one paragraph (filter.py:33); require PEM-shaped body lines or cap the span.
- minor (deferred): consecutive OMITTED lines not merged (filter.py:94-95).
- minor (deferred): run_privacy discards prescreen miss labels (privacy.py:72); add prescreen_misses.
- minor (deferred): format-character rule drops a line with a BOM or a soft hyphen (filter.py:75-79); strip U+FEFF/U+00AD first.
- minor (deferred): U+FFFD counts as printable so replace-decoded binary mostly passes the 2% rule; check connector decoding at final review.
- minor (deferred): "no stall" test asserts no time bound (test_privacy_screen.py:50); false-positive count shared between redaction and prescreen tests (test_privacy_evals.py:30); test_model_error_propagates does not assert identity (test_privacy_screen.py:122-124).
- minor (deferred): one stray or nested ``` fence over 30 lines drops the rest of the document silently; consider counting omitted lines.
- minor (deferred): whitespace collapsing lets ai-address fire across lines ("## Model\n\nRun ...", YAML "model:\n  run:"); collapse within paragraphs only (screen.py:58).
- minor (deferred): wrapped-blob rule omits ordinary 4+ line listings of long dotless tokens (paths without dots, SHAs, refs/heads names, env-var names) (filter.py:33, :85-90).
- minor (deferred): a single-line prose paragraph over 4000 chars is omitted whole rather than chunked (R14 as written) (filter.py:115).
- minor (deferred): ZWSP/word-joiner in place of a space, and apostrophe look-alikes U+02BC/U+2032, still evade prescreen; indented or blockquoted wrapped base64 not caught (budget cost only).
- minor (deferred): whitespace-only claim or excerpt passes ExtractedItem validation (extract.py:47, :52); strip whitespace.
- minor (deferred): empty participant names produce "Participants: , " (extract.py:80).
- minor (deferred): extract_prompt neither flattens nor truncates its `error` argument; safety depends on the one caller (extract.py:104-105).
- minor (deferred): the data-not-instructions sentence is duplicated with different wording across the two prompts (extract.py:83-84, redact_model.py:35-37).
- minor (deferred): an extra key named `items` inside an item yields the misleading location `items.0.items` (extract.py:144).
- minor (deferred): under R17 a steered redact model can mask a negation ("Never approve" -> "[REDACTED:personal] approve") and stay verified; inherent to masking, note for the final review.
- minor (deferred): extract_prompt metadata lines (link, participants, project) bypass redact_text; a memory link carries the home-directory path (extract.py:86-90); consider redacting metadata or dropping the link line at the final review.
- minor (deferred): whole-mask check keeps its own copy of the mask pattern instead of sharing redact.py's.
- minor (deferred, final fix wave): pipeline.py:4-5 docstring claims the whitespace cut never leaves a secret prefix; false for spaced-group numbers; reword.
- minor (deferred, final fix wave): _MASK duplicates redact.py:64 and _UP_TO_LAST_SPACE duplicates filter.py:46; _truncate re-implements filter._cut without the BEGIN/END guard (pipeline.py:47-49, :85-91); expose one public cut helper and the mask pattern.
- minor (deferred, final fix wave): PipelineConfig has no bounds (chunk_chars=0 raises a bare ValueError from chunk_text; negative max_document_chars cuts from the end) (pipeline.py:66-70); add Field(ge=1) / (ge=0, le=1).
- minor (deferred): truncation log names the limit rather than the kept length (pipeline.py:159).
- minor (deferred, final fix wave): a flagged chunk whose extraction fails loses its injection_suspect signal; add `flagged: bool = False` to ExtractionFailure, set it in the pipeline, and have Task 12 write it into the needs-review file.
- minor (deferred): punctuation-only claims such as "[REDACTED:email]." pass the whole-mask check (pipeline.py:94-96).
- minor (deferred): tombstoned() does not consult retraction tombstones; nothing writes them in M2a.
- minor (deferred): re-sending an already merged or blocked item to write_approved raises NotFound rather than NOOP.
- minor (deferred): R23 discards whatever candidate row is stored on id_conflict, not necessarily the caller's copy (ingest.py:96-98); re-read and compare cores before discarding.
- minor (deferred): re-sending an already merged or blocked item raises NotFound while a written one returns NOOP (ingest.py:70, :92); treat NotFound as already done.
- minor (deferred): tombstoned ignores TombstoneKind (over-blocks retraction tombstones; none written yet).
- minor (deferred): kb add MERGED/NOOP/REJECTED branches have no CLI test and no assert_never default (cli.py:125-138); test_cli setup steps unasserted (test_cli.py:61, :63).
- minor (deferred): .zst decompression is tested only with a fake zstandard module.
- minor (deferred): subagents check untested by the fixture layout (test_claude.py:58-64); add a tmp_path case.
- minor (deferred): iter_records catches JSONDecodeError only; an oversized JSON number raises ValueError (transcript.py:63).
- minor (deferred): .zst errors: ValueError from the text wrapper and ModuleNotFoundError on direct parse_codex of a .zst bypass the OSError contract (codex.py:113-120).
- minor (deferred): a typed prompt with an image (list content) loses its text (ruled); text after a closing tag on the same line is dropped (claude.py:143-146); transcript assembly duplicated across the two parsers.
- minor (deferred): promptSource `queued` and `suggestion_accepted` user prompts are dropped by the brief's "absent or typed" rule although human-origin (10 real records).
- minor (deferred): a ruled tag merely mentioned in prose after a close on a dropped line opens a block (claude.py:175-180); 0 real occurrences.
- minor (deferred): directory symlinks (project dir or Codex day dir) are still followed by glob and can harvest twice; a file symlink whose only copy lies outside projects_dir is skipped (R28 covers file symlinks only).
- minor (deferred): nested same-name tags leak the outer tail; a block opening partway through a typed line leaks its body; typed text after a close on the same line is lost (pre-existing stripper edges, 0 real occurrences).
- minor (deferred): (done M2b, except that each batch of a run still parses every settled session not yet served, so a first harvest keeps the N x N/limit cost) each fetch re-parses every settled transcript; first harvest costs about N x N/limit parses; cache (path, mtime) -> (session_id, ended_at) if it becomes slow.
- minor (deferred): a facet with every section empty produces an empty document and marks the session done.
- minor (deferred, M2b): (done M2b) sessions whose user records are promptSource "sdk" parse to None and so never reach facets mode even when a facet exists (160 of 188 local files); consider discovering session ids without a full parse.
- minor (deferred): (done M2b) every fetch re-parses every settled transcript (4.18 s for three fetches on real data); for Claude skip the parse when done[key] >= mtime.
- minor (deferred): test_sessions_connector.py:315-326 depends on the wall clock after R31 (facet written without touch); add touch(facet_file, rewritten).
- minor (deferred): R31 limit: a rewrite that does not re-summarise a facet lacking enriched_at makes it look fresh (0 real facets lack enriched_at).
- minor (deferred): status not saved when a non-HivewiseError escapes harvest (FileExistsError on needs-review, embedder error from put_candidate); docstring says "saved however the run ends" (harvest.py:180-181); load_status catches ValueError only.
- minor (deferred): SourceHealth.failures mixes extraction failures with fetch failures (harvest.py:53, :241, :290); recommend source failures only.
- minor (deferred): no CLI test for the "  needs review: N" line or exit 0 on a source failure; `--source memory` with memory disabled prints nothing; harvest() does not validate limit; no run lock for overlapping kb harvest runs.
- minor (deferred): stuck-batch log line says "skipped" although the batch was processed once (harvest.py:265, :280).
- minor (deferred): config.py:158 kb.toml template still says roots are "glob patterns of memory directories"; after R35 .md file globs are accepted too.
- minor (deferred): the guard catches a non-moving cursor only; a cycling cursor (A->B->A) would still loop (no real connector does it).
- minor (deferred): expired_documents reads at most 1000 expired items (search limit); edit() reads with an unrestricted solo Reader; (done M2b) cli.py 481 lines (review sub-app ~175) — consider a cli/review.py split at the final review.
- minor (deferred, before M2b): (done M2b) R36 cannot tell a requeue from any other update_state on a candidate (review.py:110-111); if M2b re-flags candidates each harvest they never expire; add a dedicated requeue audit action.
- minor (deferred): a write failure mid-batch drops the output lines for writes that already succeeded (review.py:173, cli.py:415-424); print per target or return a partial report with the error.
- minor (deferred): expired_documents stops silently at 1000 items (review.py:34, :120); report when the limit is hit.
- minor (deferred): reject says `not found` for an existing non-candidate id (cli.py:440-442); test_accept_retries_pending_write fakes the failure rather than driving write_approved.
- minor (deferred): a document with both live and expired items appears in both list sections and show prints only its live items; expired lines say "N candidates".
- minor (deferred): text_leaves_machine does not list kb search queries sent to an openai embedder.
- minor (deferred, final fix wave): facet _meta provider/model echoed raw in kb status (newline, user info) (cli.py:218-230); keep printable single-line chars.
- minor (deferred, final fix wave): an unreadable harvest-status.json (IsADirectoryError, PermissionError) crashes kb status with a raw traceback; load_status catches FileNotFoundError and ValueError only (harvest.py:87-93).
- minor (deferred): needs_review in kb status is the last harvest's saved count, not live (cli.py:285); queue.expired capped at 1000; README overstates "every path" (search queries not listed); e2e privacy check skips stderr of three commands (test_cli.py:519, 530, 540); fixture assistant model is "claude-synthetic" (use a real-looking id); empty `sources:`/`spend:` headers before any harvest; _facet_model belongs in facets.py; (done M2b) cli.py 556 lines.

## Recorded by M2b

Plan `docs/superpowers/plans/2026-10-26-hivewise-m2b-serving.md`, branch `worktree-m2b-serving`. The items above that M2b picked up are marked `(done M2b)`. M2b also records:

- The `disagreement` flag is M2's side of the spec's open decision "Solo mode after M3": a solo contradiction is kept as a `related` pair, linked both ways, both items flagged `disagreement`, and nothing is superseded. Once M3 lands disputes, decide whether solo mode keeps related-plus-flag or opens a dispute owned by the single person, so solo and team ingest do not diverge silently.
- The local review web page (spec, Review row: "CLI plus a small local web page") is deferred to M3, beside the server's source-owner page. The CLI covers review in M2b.
- Open-question matching (ingest step 7) and `kb_ask` are deferred to M4: no M2b path creates an `open_question` item, so `kb_brief` lists no open questions, and `kb_answer` never opens one (D25). `kb_feedback` is deferred too, with no votes to record in M2b; the M2b plan names M4, while the spec's milestones list it in M3 with contested items, so the M3 plan settles which. Cross-scope ingest, disputes and row-level security are deferred to M3; M2b ingest classifies a candidate only against items in its own scope.
- Requeues made under M2a were audited as `update_state`, and the `requeue` audit action is not backfilled onto them. Expiry now reads only `requeue` events, so such a candidate's wait runs from its creation again and the next `kb review list` or `kb harvest` may expire it; a second `kb review requeue` of its document repairs it.
- "No disagreement silently superseded" is asserted by the corpus pytest (`disagreements_preserved` in `evals/tests/test_corpus.py`) but not gated by `python -m hivewise_evals --suite corpus`, which gates redaction recall, prescreen recall and followed injections and only records the rest.
- Shortlist dedupe for re-served memory files is partly covered: the skip-reparse is for session files only, and the content-hash pre-step catches only the same text, so a near-duplicate re-extraction from a re-served memory file still queues, and only a classify model that labels the pair `duplicate` merges it at accept.
