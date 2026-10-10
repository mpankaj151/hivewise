# Hivewise design

Status: approved design, M1 not started. Source of record: the brainstorm doc "AI Brain Harvester — brainstorm & grill" (rev 35, 2026-10-10).

Hivewise harvests knowledge from a team's AI sessions, meetings, chat and agent memory into one self-improving knowledge base that any LLM or agent can query. A question is answered from the knowledge base first. When it can't be answered, the gap stays open until new material fills it or a named expert answers.

## Decisions

| # | Decision | Answer |
| --- | --- | --- |
| D1 | What gets harvested | Three source families combined: AI sessions, people (meetings, threads), agent runs and memory |
| D2 | Audience | Public, model-agnostic; works with any LLM or agent |
| D3 | Sources | Meeting notes and recording transcripts, Slack, chat and agent session transcripts, agent memory; open to more via connectors |
| D4 | Learning loop | Answer from the KB first; unanswered questions stay open and close when new material arrives; harvest runs daily |
| D5 | Scope | Team or org: shared KB, per-member harvesting, refreshed daily |
| D6 | Storage | Pluggable store: Postgres + pgvector (default), SQLite + sqlite-vec (solo), git markdown with a local vector index. `kb export` / `kb import` move between them |
| D7 | Unanswered questions | Queued with a link back; new material matched against it; a named expert (topic-owners file, else top author on the topic) is asked, rate-limited, escalating after N days; asker notified |
| D8 | Deployment | Self-hosted OSS in three tiers: solo (SQLite), team (Docker Compose), org (Helm). Each member runs a local harvester; only approved items reach the team server. Bring-your-own model. No hosted service in v1 |
| D9 | Conflicts | Classified at ingest. Change over time: supersede, keep history. Different context: keep both, scoped. Real disagreement: mark disputed, topic owner rules, ruling supersedes both. Agents cite both sides meanwhile |
| D10 | Interface | MCP server and HTTP API over one core. Plain files plus an instructions file as fallback. Every call carries agent identity plus the person it acts for |
| D11 | Privacy | Extract and redact on the member's machine; member approves each item in a daily review queue; each source is opt-in |
| D12 | Approach | Own pipeline with a pluggable core (rejected: plain RAG over raw sources; extending a per-agent memory library) |
| D13 | Trigger moments | Re-deriving a past decision; cold-starting an agent session; writing docs or a journal; finding something an AI said; turning a meeting transcript into answerable knowledge |
| D14 | Cold start | `kb_brief(scope, project, since)`: recent decisions, open questions, active disputes. Wired to session-start hooks where supported |
| D16 | Verbatim recall | `kb recall` runs locally over the member's own raw index, never shared |
| D17 | Digests | `kb_search` with date and scope filters in v1; `kb_digest` later |
| D18 | 30-day success | A teammate's question in Slack gets a cited answer harvested from someone else's session within one day of that session |
| D19 | v1 non-goals | No fine-tuning, no realtime capture during a session, no hosted service, no sharing of raw chats |
| D20 | Language | Python monorepo |
| D21 | Name | Hivewise. CLI is `kb`, with `hive` as an alias |
| D22 | Licence | Apache-2.0 |

**Repo boundary.** This repo holds only code: connectors, harvester, ingest, store adapters, serving. Each team's knowledge lives in its own private store and never enters this repo. The repo stays private until M5, then goes public.

## Architecture

Two runtimes over one shared core.

- **Member side.** `kb harvest` runs daily on each member's machine (launchd, systemd or Task Scheduler). `kb review` handles approvals.
- **Team side.** `kb server` runs ingest, the scheduler for team sources, and serving over MCP and HTTP.
- **Shared core.** Item schema, connector SDK, store-adapter interface, model-provider layer.

```mermaid
flowchart LR
  C[Connectors] --> H[Local harvester<br/>extract, redact, review]
  H -->|approved, signed| I[Team ingest<br/>dedupe, classify, match]
  T[Team connectors<br/>Slack, meetings] --> I
  I --> S[(Store adapter)]
  S --> V[Serving<br/>MCP + HTTP]
  V --> A[Any agent]
```

| Component | Responsibility | v1 scope |
| --- | --- | --- |
| Connector SDK | `fetch_since(cursor) -> list[RawDoc]`; each RawDoc has text, author, time, source link, scope hint | Agent and chat sessions, agent memory files, meeting notes and transcripts (.md, .vtt, .docx), Slack |
| Local harvester | Chunk, extract candidate items against a JSON schema, redact (secret scanner, personal-detail detection, model pass), local review queue, push approved items signed | CLI plus a small local review web page |
| Team ingest | Dedupe (content hash plus embedding similarity), classify against neighbours (D9), supersede / dispute / link, match open questions (D7), notify, write. Idempotent by item id | Batch after the daily window, and on each push |
| Store adapters | `put`, `get`, `search(text + vector, filters)`, `history`, `forget` | Postgres + pgvector, SQLite + sqlite-vec, git with a local index |
| Serving | `kb_search`, `kb_answer`, `kb_ask`, `kb_add`, `kb_feedback`, `kb_brief`. Hybrid keyword and vector retrieval, rerank, filter by scope and status | MCP and HTTP over one core |
| Model layer | Bring-your-own model per role (extract, classify, answer, embed): OpenAI-compatible, Anthropic, or local. Embedding model fixed per KB; changing it triggers a re-embed | Config file |
| Notifier | Messages askers and experts; runs dispute threads | Slack and email |

## Item schema

One item per distilled piece of knowledge.

| Field | Meaning |
| --- | --- |
| id | Stable hash of the normalised claim plus scope |
| kind | fact, decision, how-to, preference, open_question |
| claim | One self-contained statement that makes sense out of context |
| topics | Tags for owner routing and retrieval |
| scope | person, team or org, plus its id |
| sources[] | Type, link back, excerpt, capture time |
| author | Person the claim came from, plus the harvester that extracted it |
| valid_from / valid_to | When the claim holds |
| status | active, superseded, disputed, retracted |
| supersedes[] / related[] | Links to other items |
| confidence | Extraction confidence, adjusted by feedback |
| approval | Who approved it and when |

Embeddings and indexes are derived from these fields and are never the source of truth.

## Data flows

- **Daily harvest.** Member connectors, extract, redact, review queue, approved items pushed to the team server. Team-server connectors run on their own schedule. Ingest then dedupes, classifies, supersedes or disputes, matches open questions, notifies and writes.
- **Question.** Agent calls `kb_answer`. Retrieval is hybrid and filtered by scope and status, then reranked. The answer carries citations and a confidence score. Disputed items return both sides. Below the threshold the answer is "unknown" and the question goes to `kb_ask`, which opens a question, asks the expert, and closes later from harvested material.
- **Feedback.** `kb_feedback` adjusts an item's confidence. Enough "wrong" votes open a dispute.
- **Cold start.** A session-start hook calls `kb_brief` and injects the result.

### Conflict kinds

| Kind | Example | Handling |
| --- | --- | --- |
| Change over time | "Deploys are Friday" (March), "deploys are Tuesday" (June) | Newer supersedes older; both keep validity dates |
| Different context | "Retention is 30 days" (team A), "90 days" (finance) | Both kept, each scoped |
| Real disagreement | Two people state different current facts | Both marked disputed; topic owner rules; ruling supersedes both |

While a dispute is open, agents cite both sides and lead with the better-supported one: authoritative source over chat, then recency, then the topic owner, then independent confirmations, then feedback.

## Error handling

Fail closed on privacy, fail soft on availability.

- **Connectors** are cursor-based and at-least-once with per-source retry and backoff. One failing source never blocks others. `kb status` shows per-source health.
- **Extraction** output is schema-checked, retried once with the error, then sent to a needs-review bucket. Low-confidence items are never auto-published.
- **Redaction fails closed.** Any redaction error keeps the item on the member's machine.
- **Push queue** persists locally and resends. Ingest is idempotent by id.
- **Model outage** pauses harvesting. Serving falls back to search only and says synthesised answers are unavailable.
- **Writes** are transactional per batch. The git adapter rebases and retries on non-fast-forward. Re-embedding runs in the background and switches over when complete.

## Security

- **Identity.** People sign in with OIDC. Each agent has a service token, and every call names the person it acts for.
- **Scope** is enforced in the store: Postgres row-level security, one git repo per scope, SQLite single-user.
- **Prompt injection.** Harvested text is always data. Prompts separate source text from instructions. Items never carry instructions. The answering model's only write tool is `kb_ask`.
- **Integrity.** Harvesters sign pushes. Every write, supersede and forget is audit-logged.
- **Secrets.** Secret scanner and entropy check run before the review queue.
- **Erasure.** `kb forget` removes an item, its indexes and exports; the git adapter rewrites history.
- **Residency.** Fully self-hosted. Model calls go only to the configured endpoint; a local model allows offline use.

## Evaluation and testing

- **Contract tests** every store adapter must pass, plus connector tests on recorded samples.
- **Golden corpus**: a synthetic team with fake meetings, Slack threads and agent sessions, seeded with known facts, conflicts and planted secrets.
- **Metrics**: extraction precision and recall; redaction recall, where anything under 100% on planted secrets blocks release; conflict-classification accuracy; answer groundedness; "unknown" calibration; brief usefulness.
- **End to end**: a Docker Compose run that harvests, auto-approves, ingests and queries over MCP with a test agent. Evals run in CI on every prompt or model change.

## Repo layout

```
core/        schema, adapter interface, model layer
adapters/    postgres, sqlite, git
connectors/  sessions, agent-memory, meetings, slack
harvester/   CLI and review UI
server/      ingest, scheduler, notifier, MCP, HTTP
evals/       golden corpus and metrics
deploy/      compose and helm
docs/
```

## Milestones

Each milestone is gated by its evals.

1. **M1 Core.** Schema, SQLite adapter, model layer, contract tests, minimal CLI.
2. **M2 Solo loop.** Session and agent-memory connectors, harvester with review UI, MCP server with `kb_search`, `kb_answer`, `kb_brief`. Done when a solo user's new session opens with a brief.
3. **M3 Team.** Postgres adapter, server ingest, conflict classification, signed pushes, identity and scopes.
4. **M4 Team sources.** Slack and meeting connectors, `kb_ask` with open questions, expert routing, notifier. Done when D18 is met.
5. **M5 Release.** Git adapter, export and import, Helm chart, docs, repo made public.

The M1 task breakdown lives in the brainstorm doc and becomes `docs/superpowers/plans/` once the writing-plans step runs.
