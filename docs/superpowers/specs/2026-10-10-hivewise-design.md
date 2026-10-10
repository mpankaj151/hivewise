# Hivewise design

Status: approved design, revised after review round 1 on 2026-10-10. M1 not started. Source of record: the brainstorm doc "AI Brain Harvester — brainstorm & grill".

Hivewise harvests knowledge from a team's AI sessions, meeting transcripts, Slack and agent memory into one self-improving knowledge base that any LLM or agent can query. A question is answered from the knowledge base first. When it can't be answered, the asker can open a question, which stays open until new material fills it or a named expert answers.

## Decisions

| # | Decision | Answer |
| --- | --- | --- |
| D1 | What gets harvested | Three source families combined: AI sessions, people (meetings, threads), agent runs and memory |
| D2 | Audience | Public, model-agnostic; works with any LLM or agent |
| D3 | Sources | Meeting notes and recording transcripts, Slack, chat and agent session transcripts, agent memory; open to more via connectors |
| D4 | Learning loop | Answer from the KB first; open questions close when new material arrives; harvest runs daily |
| D5 | Scope | Team or org: shared KB, per-member harvesting, refreshed daily |
| D6 | Storage | Pluggable store: Postgres + pgvector (default), SQLite + sqlite-vec (solo), git markdown with a local vector index. `kb export` / `kb import` move between them |
| D7 | Open questions | Amended by D25. An open question is queued with a link back, new material is matched against it, and a named expert is asked, rate-limited, escalating after a configured number of days. The asker is notified |
| D8 | Deployment | Self-hosted OSS in three tiers: solo (SQLite), team (Docker Compose), org (Helm). Each member runs a local harvester. Bring-your-own model. No hosted service in v1 |
| D9 | Conflicts | Classified at ingest. Change over time: supersede, keep history. Different context: keep both, scoped. Real disagreement: mark disputed, topic owner rules, ruling supersedes both |
| D10 | Interface | MCP server and HTTP API over one core. Plain files plus an instructions file as fallback |
| D11 | Privacy | Amended by D24. Every source passes the privacy pipeline and a human approval before its items are shared. Each source is opt-in |
| D12 | Approach | Own pipeline with a pluggable core (rejected: plain RAG over raw sources; extending a per-agent memory library) |
| D13 | Trigger moments | Re-deriving a past decision; cold-starting an agent session; writing docs or a journal; finding something an AI said; turning a meeting transcript into answerable knowledge |
| D14 | Cold start | `kb_brief` returns recent decisions, open questions and active disputes for a project. Wired to session-start hooks where supported |
| D16 | Verbatim recall | `kb recall` runs locally over the member's own raw index, never shared |
| D17 | Digests | `kb_search` with date and scope filters in v1; `kb_digest` later |
| D18 | 30-day success | A teammate's question in Slack gets a cited answer harvested from someone else's session within one day of that session |
| D19 | v1 non-goals | No fine-tuning, no realtime capture during a session, no hosted service, no sharing of raw chats |
| D20 | Language | Python monorepo |
| D21 | Name | Hivewise. CLI is `kb`, with `hive` as an alias |
| D22 | Licence | Apache-2.0 |
| D23 | Code repo | Private, code-only repo until M5, then public |
| D24 | Team-source privacy | Team sources (Slack channels, meeting series) are opt-in by their source owner, run the same privacy pipeline on the server, and wait in a review queue owned by that source owner or a named delegate |
| D25 | Explicit asks | `kb_answer` never opens a question. It returns "unknown" with a suggestion to ask. Only an explicit `kb_ask` from an agent or person opens one |
| D26 | Session connector | Reuse session-browser where installed; it is optional, never a dependency. Facets mode reads its registry and per-session facets when installed. Native mode uses its parsers, vendored under the MIT licence with the notice kept |
| D27 | Agent identity | Agent tokens are bound at issuance to one person or to a fixed set of team and org scopes. Acting for anyone else requires that person's own token through on-behalf-of exchange |
| D28 | Scope visibility | A reader sees their own person scope, their teams and their org, and nothing else |
| D29 | Item identity | Items get a stable random id at creation. Approved items are immutable; a correction is a new item that supersedes the old one |

**Repo boundary.** This repo holds only code. Each team's knowledge lives in its own private store and never enters this repo.

## Architecture

Two runtimes over one shared core. Ingest lives in the core, so solo mode runs it in-process and the team server wraps the same module.

- **Member side.** `kb harvest` runs daily on each member's machine (launchd, systemd or Task Scheduler). `kb review` handles approvals. In solo mode it also runs ingest and serving locally.
- **Team side.** `kb server` runs ingest, the team-source harvester, auth, notifier, and serving over MCP, HTTP and the Slack app.
- **Shared core.** Item schema, connector SDK, privacy pipeline, ingest, store-adapter interface, model layer.

```mermaid
flowchart LR
  MC[Member connectors] --> MP[Privacy pipeline<br/>on member machine]
  MP --> MR[Member review]
  MR -->|signed push| I[Ingest]
  TC[Team connectors] --> TP[Privacy pipeline<br/>on server]
  TP --> TR[Source-owner review]
  TR --> I
  I --> S[(Store adapter)]
  S --> V[Serving<br/>MCP, HTTP, Slack]
```

| Component | Responsibility | v1 scope |
| --- | --- | --- |
| Connector SDK | `fetch_since(cursor) -> (docs, next_cursor)`. Each doc has text, author identity, time, source link, scope hint. The runtime stores the cursor only after the batch is durably queued, so delivery is at-least-once | Sessions, agent memory files, meeting notes and transcripts (.md, .vtt, .docx), Slack |
| Sessions connector | Facets mode reads session-browser's registry and facet files, and passes each facet plus session metadata to extraction instead of the raw transcript. Native mode parses Claude Code, Codex CLI, Copilot CLI and OpenCode transcripts with parsers vendored from session-browser, and drops tool output and file dumps before chunking. The mode is chosen per session: facets when session-browser is installed and has summarised that session, native otherwise. Session-browser is optional and never a dependency; without it every session uses native mode, which spends more extraction tokens | Both modes |
| Privacy pipeline | See its own section. Same code on member machines and on the server | Deterministic redaction, injection screen, extraction, model redaction |
| Review | Member queue for member sources; source-owner queue for team sources. Pending items expire after a configurable period, 14 days by default | CLI plus a small local web page; server web page for source owners |
| Ingest | Dedupe, classify, order, link, match open questions, write. See its own section | In-process for solo, inside `kb server` for teams |
| Store adapters | The interface in "Store adapter interface" | Postgres + pgvector, SQLite + sqlite-vec, git with a local index |
| Serving | Tools in "Serving". The internal answer model has no tools | MCP, HTTP, Slack app |
| Model layer | Bring-your-own model per role: extract, redact, screen, classify, answer, embed. OpenAI-compatible, Anthropic or local endpoints. Embedding model is fixed per KB; changing it triggers a background re-embed. A `rerank` role is reserved for later | Config file |
| Notifier | Messages askers, experts and source owners; runs dispute threads | Slack and email |

## Privacy pipeline

Every source, member or team, passes these steps in order. A failure at any step keeps the material where it is.

1. **Fetch** through the connector, from its cursor.
2. **Filter.** Drop tool output, file dumps and binary content.
3. **Deterministic redaction** on raw chunks, with no model involved: secret-scanner rules, an entropy check, personal-detail patterns, and configurable blocklists. If this step errors, the chunk is dropped and logged. It never reaches a model.
4. **Injection screen.** The `screen` role flags text that addresses instructions to an AI. Flagged chunks still go to extraction, but their items carry an `injection_suspect` flag and need explicit review.
5. **Extraction.** The `extract` role produces candidate items against the JSON Schema.
6. **Model redaction** on candidate items, catching contextual personal details the patterns missed. If it errors, candidates stay local and flagged.
7. **Review** by the member or the source owner.
8. **Approve, sign and send.** Members push signed items to the server. Server-side approvals go straight to ingest.

With a remote extraction model, text that passed deterministic redaction reaches that provider. Teams that cannot accept this point the `extract`, `redact` and `screen` roles at a local model. `kb status` lists which roles leave the machine.

## Identity and scopes

- **People.** A person record holds a display name and linked identities: OIDC subject, Slack user id, git email, and transcript speaker names. Speaker names are linked only when the person or an admin confirms them, never by name match alone. Unlinked speakers stay plain names.
- **Scopes.** `person:<id>`, `team:<id>`, `org:<id>`. A reader sees their own person scope, every team they belong to and their org (D28). A person-scoped item is visible only to that person.
- **Principals.** People sign in with OIDC. Agents use service tokens bound at issuance (D27), either to one person or to a fixed list of team and org scopes for shared bots. A scope-bound bot can never read person scopes. Acting for any other person requires on-behalf-of exchange with that person's OIDC token. A mismatch is rejected and audit-logged.
- **Harvester keys.** `kb init` creates an Ed25519 key pair. The public key is enrolled to the person through an OIDC-authenticated call. Ingest verifies every signature and rejects revoked keys.
- **Solo mode** has one implicit person and no auth.

## Item schema

One item per distilled piece of knowledge.

| Field | Meaning |
| --- | --- |
| id | ULID assigned when the candidate is created; never changes (D29) |
| content_hash | sha256 of normalised claim plus scope, used only for dedupe. Normalisation: Unicode NFKC, casefold, collapse whitespace, strip trailing punctuation |
| schema_version | Integer schema version |
| kind | fact, decision, how-to, preference, open_question |
| claim | One self-contained statement that makes sense out of context |
| topics | Tags for owner routing and retrieval |
| project | Optional. Normalised git remote URL, else folder name. Used by `kb_brief` |
| scope | `person`, `team` or `org`, plus its id |
| sources[] | Type, link back, excerpt, captured_at. Excerpts are redacted, capped at 280 characters by default, shown in review, and can be turned off per source family |
| author | person_id the claim came from, plus the harvester id |
| corroborated_by[] | Other person_ids whose duplicate items merged into this one |
| valid_from / valid_to | When the claim holds. valid_from defaults to the earliest source captured_at |
| ingested_at | Assigned by ingest on write |
| status | candidate (local only), active, superseded, disputed, contested, retracted |
| links[] | Typed links: supersedes, refines, disputes, answers, duplicate_of, related |
| extraction_confidence | Set once by extraction |
| trust | Starts from source authority; moved by corroboration and feedback |
| flags[] | For example injection_suspect, low_confidence |
| approval | Approver person_id and approved_at |
| signature / signer_key_id | Harvester signature over the item's canonical JSON |
| question | Only for open_question: asked_by, asked_at, origin_link, assigned_expert, escalations[], answered_by, closed_at |

Answer confidence is computed per query and never stored. Embeddings and indexes are derived from these fields and are never the source of truth.

Candidates can be edited freely before approval and keep their id. After approval an item never changes except for status, links, trust and corroboration. A correction is a new item that supersedes it.

**Supporting records:** Person; ConnectorState (connector, scope, cursor, updated_at); AuditEvent (time, actor, on-behalf-of, action, item id, content hash, never claim text); Tombstone (item id, content hash, time) for propagating erasure; KBMeta (embedding model, schema version).

## Store adapter interface

Every call takes the reader principal, and adapters enforce visibility.

- `put(items)` writes a transactional batch, idempotent by id.
- `get(id, reader)` returns one item.
- `search(query, reader)` takes text, an optional vector, and filters for scope, status, kind, project, topics, valid dates and ingested dates, plus k.
- `neighbours(item, k, scopes)` returns a keyword and vector shortlist restricted to the given scopes.
- `link(from_id, type, to_id)` adds a typed link.
- `history(id)` returns entries ordered by time: the supersede chain in both directions, plus that item's audit events.
- `forget(id)` erases the item and returns an erasure report.
- `get_cursor`, `set_cursor`, `append_audit`, `query_audit` and `tombstones_since` manage the supporting records.
- `capabilities` flags vector search, row-level security and history rewrite.

Visibility is enforced in the store: Postgres row-level security keyed on the verified principal, one git repo per scope, SQLite single-user.

## Ingest

For each approved item:

1. **Exact duplicate.** A content_hash match in a scope the author can read merges: sources are appended, the author joins corroborated_by, the earliest author stays author, and trust rises.
2. **Shortlist.** `neighbours` over the scopes the author can read, above a similarity threshold.
3. **Same-claim check.** The `classify` role labels each shortlisted pair: duplicate, refines, supersedes, contradicts, different_context or unrelated. Embedding similarity alone never merges, so "deploys are Friday" and "deploys are Tuesday" reach the classifier. Thresholds and k live in config and are tuned on the golden corpus.
4. **Order.** "Newer" means later valid_from, falling back to the earliest source captured_at. Arrival order never decides. A late-arriving older item is written as superseded, with valid_to set to the newer item's valid_from.
5. **Dispute.** A contradiction that ordering can't explain marks both items disputed and opens a dispute thread with the topic owner.
6. **Match open questions** in readable scopes. A confirmed answer links `answers`, closes the question and notifies the asker.
7. **Write and audit.**

Ingest never compares an item with items its author cannot read. No merge, notice or dispute can reveal an unreadable item, and notices go only to people who can read every item they mention.

**Cost controls.** Each role has a per-run token budget in config. A harvest that hits its budget stops cleanly and resumes from its cursor next run, and `kb status` shows spend. Classification runs only on shortlisted pairs. Facets mode extracts from summaries rather than raw transcripts.

## Serving

| Tool | Behaviour |
| --- | --- |
| kb_search(query, scope?, filters) | Matching items with sources |
| kb_answer(question, scope?) | Answer with citations and per-query confidence, or status unknown with a suggestion to ask. Disputed items return both sides. Never opens a question (D25) |
| kb_ask(question, where) | Opens an open question for the verified principal, with a link back |
| kb_add(claim, source) | Creates a candidate in the review queue of the person the agent is bound to or acts for. A scope-bound bot's candidates go to its registered owner. Never active without approval |
| kb_feedback(item, helpful or wrong, note?) | Adjusts trust |
| kb_brief(project?, scope?, since?) | Recent decisions, open questions and active disputes. since is compared with ingested_at and defaults to 14 days |

Every response returns items as structured fields inside a data envelope, never as free text an agent might read as instructions. The internal answer model receives retrieved items as delimited data and has no tools.

**Retrieval.** Keyword and vector results are combined by reciprocal rank fusion, then boosted by trust and recency, then filtered by reader scope and status. Active and disputed items are returned; superseded items appear only when the query asks about a past date. There is no rerank model in v1.

**Slack app (M4).** A mention or slash command calls `kb_answer` and replies in the thread with citations. On unknown, an "Ask the team" button calls `kb_ask`.

`kb recall` (D16) is a local command over the member's raw index and is not exposed by the server.

## Data flows

- **Member harvest.** Daily: connectors, privacy pipeline, member review, signed push, ingest.
- **Team-source harvest.** On the server schedule: connectors, privacy pipeline, source-owner review, ingest.
- **Question.** An agent calls `kb_answer`. On unknown, the agent or person may call `kb_ask`. The open question goes to the expert from the owners file and closes when ingest matches an answer.
- **Feedback.** Enough "wrong" votes mark a single item contested. The topic owner either confirms it, which returns it to active, or retracts it.
- **Cold start.** A session-start hook calls `kb_brief` for the current project and injects the result.

### Conflict kinds

| Kind | Example | Handling |
| --- | --- | --- |
| Change over time | "Deploys are Friday" valid from March, "deploys are Tuesday" valid from June | The later valid_from supersedes; both keep validity dates |
| Different context | "Retention is 30 days" for team A, "90 days" for finance | Both kept, each scoped |
| Real disagreement | Two people state different current facts for the same period | Both disputed; topic owner rules; ruling supersedes both |

While a dispute is open, agents cite both sides and lead with the better-supported one: authoritative source over chat, then later valid_from, then the topic owner, then corroboration, then trust.

### Topic owners

`owners.toml` in the server config directory maps topic patterns to an ordered list of experts. Teams keep it in their private deployment config repo, and the server reloads it on change. With no match, the expert is the top author on the topic among people who can read the question's scope.

## Error handling

Fail closed on privacy, fail soft on availability.

- **Connectors** are cursor-based and at-least-once, with per-source retry and backoff. One failing source never blocks others. `kb status` shows per-source health.
- **Redaction fails closed.** A deterministic-redaction error drops the chunk before any model sees it. A model-redaction error keeps candidates local and flagged.
- **Extraction** output is schema-checked and retried once with the error attached. After that the chunk goes to a needs-review bucket. Low-confidence items are flagged in review.
- **Approval** is always human. Auto-approve exists only as a test fixture enabled by `HIVEWISE_TEST=1`; production builds reject it.
- **Push queue** persists locally and resends. Ingest is idempotent by id.
- **Model outage** pauses harvesting. Serving falls back to search only and says synthesised answers are unavailable.
- **Writes** are transactional per batch. The git adapter rebases and retries on non-fast-forward pushes. Re-embedding runs in the background and switches over when complete.
- **Git history rewrite** after `kb forget` invalidates every clone. The adapter detects rewritten history and refuses to push from a stale clone until it re-clones.

## Security

- **Identity and scopes** as in "Identity and scopes".
- **Prompt injection.** The injection screen runs at extraction and again at ingest. Flagged items need explicit review. Responses are data envelopes, and the answer model has no tools. The golden corpus contains planted injections.
- **Integrity.** Harvesters sign pushes with enrolled keys. Every write, supersede, forget, token use on behalf of a person, and rejection is audit-logged.
- **Secrets.** Deterministic redaction runs before any model call.
- **Residency.** Fully self-hosted. Model calls go only to configured endpoints; local models allow fully offline use.

### Erasure

`kb forget` returns a report covering each surface.

| Surface | What happens |
| --- | --- |
| Store rows, embeddings, indexes | Removed in the same transaction |
| Derived exports | Regenerated without the item on the next run. Copies already taken elsewhere are out of reach |
| Audit log | Content-free, so it is kept |
| Notifier messages | Deleted through the Slack or email API where supported, otherwise listed in the report |
| Member-local queues and caches | Removed on the next harvester sync through tombstones |
| Git store | History rewrite; every clone must re-clone |
| Model providers | Out of reach; governed by the provider's retention terms |

## Evaluation and testing

- **Contract tests** every store adapter must pass, plus connector tests on recorded samples.
- **Golden corpus.** A synthetic team with fake meetings, Slack threads and agent sessions. It is seeded with known facts, duplicates, conflicts with late arrivals, cross-scope traps, planted secrets, personal details and planted injections.
- **Metrics.** Extraction precision and recall; redaction recall; dedupe precision; conflict-classification accuracy; answer groundedness; calibration of "unknown"; brief usefulness.
- **Release gates.** 100% redaction recall on planted secrets, zero scope leaks, zero followed injections. Any miss blocks a release.
- **End to end.** A Docker Compose run that harvests, approves through the test fixture, ingests, and queries over MCP with a test agent. Evals run in CI on every prompt or model change.

## Repo layout

```
core/        schema, adapter interface, model layer, privacy pipeline, ingest
adapters/    postgres, sqlite, git
connectors/  sessions (facets and native), agent-memory, meetings, slack
harvester/   CLI, review UI, push
server/      scheduler, auth, notifier, MCP, HTTP, Slack app
evals/       golden corpus and metrics
deploy/      compose and helm
docs/
NOTICE       third-party notices, including vendored session-browser code
```

## Milestones

Each milestone ends at a measurable exit.

1. **M1 Core.** Item schema and supporting records, store interface, contract suite, SQLite adapter, model layer with a deterministic fake provider, minimal CLI, eval harness v0. Exit: the contract suite is green on SQLite; add, get, search and forget round-trip offline with the fake embedder; the JSON Schema is emitted; a recall@5 baseline is recorded in CI.
2. **M2 Solo loop.** Privacy pipeline, sessions connector in both modes, agent-memory connector, in-process ingest with exact, shortlist and same-claim dedupe, review UI, MCP server with `kb_search`, `kb_answer`, `kb_brief` and `kb_add`, session-start hook, golden corpus v1. Exit: 100% redaction recall on planted secrets, zero followed injections, and a solo user's new session opens with a brief.
3. **M3 Team.** Postgres adapter with row-level security, `kb server`, OIDC sign-in, bound agent tokens and on-behalf-of exchange, person records, key enrolment and signed pushes, conflict ordering, disputes, contested items, scope-leak suite. Exit: zero scope leaks; conflict-classification baseline recorded.
4. **M4 Team sources.** Server-side pipeline, source-owner review, Slack and meetings connectors, `kb_ask`, open-question matching, expert routing with the owners file, notifier, Slack app. Exit: D18 met on the golden corpus and in a live pilot.
5. **M5 Release.** Git adapter, export and import, Helm chart, erasure reports, docs, repo made public.

## Revision log

- **Round 1 review, 2026-10-10.** A Fable 5.1 review found 4 blockers, 15 major and 6 minor issues. All were addressed. D7 and D11 were amended, and D24 to D29 were added.
