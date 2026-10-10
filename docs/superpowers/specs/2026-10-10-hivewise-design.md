# Hivewise design

Status: approved design, ready for the implementation plan. Reviewed through 24 rounds on 2026-10-10; round 24 found nothing to fix. M1 not started. Source of record: the brainstorm doc "AI Brain Harvester — brainstorm & grill".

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
| D9 | Conflicts | Classified at ingest. Change over time: supersede, keep history. Different context: keep both. Real disagreement: mark disputed, topic owner rules, ruling supersedes both |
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
| D26 | Session connector | Reuse session-browser where installed; it is optional, never a dependency. Facets mode reads its per-session facets. Native mode uses its parsers, vendored under the MIT licence with the notice kept |
| D27 | Agent identity | Agent tokens are bound at issuance to one person or to a fixed set of team and org scopes. Acting for anyone else requires that person's own token through on-behalf-of exchange |
| D28 | Scope visibility | A reader sees their own person scope, their teams and their org, and nothing else |
| D29 | Item identity | Items get a stable random id at creation. The approved core of an item is immutable; a correction is a new item that supersedes the old one |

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
| Connector SDK | `fetch_since(cursor) -> (docs, next_cursor)`. Each doc has text, structured speaker or author fields, time, source link and a scope hint. The runtime stores the cursor only after the batch is durably queued, so delivery is at-least-once | Sessions, agent memory files, meeting notes and transcripts (.md, .vtt, .docx), Slack |
| Sessions connector | Facets mode passes each session-browser facet plus session metadata to extraction instead of the raw transcript. Native mode parses Claude Code, Codex CLI, Copilot CLI and OpenCode transcripts with parsers vendored from session-browser, and drops tool output and file dumps before chunking. The mode is chosen per session: facets when session-browser is installed and has summarised that session, native otherwise. A session waits up to a configurable grace period, 48 hours by default, for its facet before falling back to native mode. Without session-browser every session uses native mode, which spends more extraction tokens | Both modes |
| Privacy pipeline | See its own section. Same code on member machines and on the server | Deterministic redaction, injection screen, extraction, model redaction |
| Review | Candidates are grouped per source document: one session, one meeting, or one channel-day. A reviewer can accept a whole document at once and reject single items. Member sources go to the member's queue; team sources go to the source owner's queue. Candidates expire after a configurable period, 14 days by default, and `kb review --requeue` brings an expired document back. `kb status` shows queue depth and expiry counts | CLI plus a small local web page; server web page for source owners |
| Ingest | Dedupe, classify, order, link, match open questions, write. See its own section | In-process for solo, inside `kb server` for teams |
| Store adapters | The interface in "Store adapter interface" | Postgres + pgvector, SQLite + sqlite-vec, git with a local index |
| Serving | Tools in "Serving". The internal answer model has no tools | MCP, HTTP, Slack app |
| Model layer | Bring-your-own model per role: extract, redact, screen, classify, answer, embed. OpenAI-compatible, Anthropic or local endpoints. The embedding model is fixed per KB; changing it triggers a background re-embed. A `rerank` role is reserved for later | Config file |
| Notifier | Messages askers, experts and source owners; runs dispute threads; carries confirm buttons. Every notice goes by direct message or email only to people who can read every item it includes. A dispute thread is a group direct message among the topic owner and the disputed items' linked authors | Slack and email |

## Privacy pipeline

Every source passes these steps in order, on the member's machine for member sources and on the server for team sources. A failure at any step keeps the material where it is.

1. **Fetch** through the connector, from its cursor.
2. **Filter.** Drop tool output, file dumps and binary content.
3. **Deterministic redaction** of the text, with no model involved: secret-scanner rules, an entropy check, personal-detail patterns, and configurable blocklists. Structured speaker and author fields are exempt, because attribution depends on them; names inside the text are redacted. If this step errors, the chunk is dropped and logged. It never reaches a model.
4. **Injection screen.** The `screen` role flags text that addresses instructions to an AI. Flagged chunks still go to extraction, but their items carry an `injection_suspect` flag and need explicit review.
5. **Extraction.** The `extract` role produces candidate items against the JSON Schema.
6. **Model redaction** on candidate items, catching contextual personal details the patterns missed. If it errors, candidates stay local and flagged.
7. **Review** by the member or the source owner.
8. **Approve and send.** Members sign approved items and push them. Server-side approvals go straight to ingest.

Text that enters through tools rather than connectors also passes steps 3 and 4. That covers `kb_ask` questions, `kb_add` claims and `kb_feedback` notes. After those steps, questions and claims are embedded and classified like any stored text, through the roles `kb status` lists. Feedback notes are neither embedded nor classified. A flagged note is stored with an injection_suspect mark and shown only in review and `kb status`, and its vote still counts.

**Where text leaves the machine.** With a remote extraction model, text that passed deterministic redaction reaches that provider. Teams that cannot accept this point the `extract`, `redact` and `screen` roles at a local model. In facets mode, the raw transcript has already gone through session-browser's own redaction and summariser, whose model is configured in session-browser. `kb status` lists every path by which text leaves the machine, including that one.

## Identity and scopes

- **People.** A person record holds a display name and linked identities: OIDC subject, Slack user id, git email, and transcript speaker names. Speaker names are linked only when the person or an admin confirms them, never by name match alone.
- **Scopes.** `person:<id>`, `team:<id>`, `org:<id>`. A team belongs to one org. A reader sees their own person scope, every team they belong to and their org (D28).
- **Wider scopes.** An org is wider than its teams, and both are wider than the person scopes of their members. Every reader of a scope can read every wider scope. Two scopes where neither is wider, such as two teams, are unrelated.
- **Principals.** People sign in with OIDC. Agents use service tokens bound at issuance (D27), either to one person or to a fixed list of team and org scopes for shared bots. A scope-bound bot token also names an owner at issuance, a person who can read every bound scope. A TokenRecord holds token id, bound person or scopes, owner, issued_at and revoked_at. Auth rejects revoked tokens. A bot token whose owner loses read access to a bound scope is suspended until an admin names a new owner. A scope-bound bot can never read person scopes. Acting for any other person requires on-behalf-of exchange with that person's OIDC token. A mismatch is rejected and audit-logged.
- **Harvester keys.** Each device runs `kb init`, which creates an Ed25519 key pair and enrols the public key to the person through an OIDC-authenticated call. A KeyRecord holds key id, person, device label, enrolled_at, revoked_at, compromised_since and reason. The person or an admin runs `kb key revoke`, optionally with a compromise time. Ingest rejects revoked keys. Items from that key with an ingested_at after the compromise time are set to held with a `key_compromised` flag, which withdraws them as described in "Withdrawal". Entries that key added to other items' merged_sources and corroborated_by after that time are removed with `unmerge`, and the affected items' trust is recomputed. The comparison uses ingested_at because the signed approved_at could be backdated. Revocations are audit-logged.
- **Solo mode** has one implicit person and no auth.

## Item schema

One item per distilled piece of knowledge. Fields marked signed form the item's core, which never changes after approval. The other fields are managed by the server through the store operations in "Store adapter interface".

| Field | Signed | Meaning |
| --- | --- | --- |
| id | yes | ULID assigned when the candidate is created (D29) |
| schema_version | yes | Integer schema version |
| kind | yes | fact, decision, how-to, preference, open_question |
| claim | yes | One self-contained statement that makes sense out of context |
| topics | yes | Tags for owner routing and retrieval |
| project | yes | Optional. Normalised git remote URL, else folder name. Used by `kb_brief` |
| scope | yes | `person`, `team` or `org`, plus its id |
| author | yes | person_id where linked, otherwise null, plus a display name and the harvester id |
| valid_from | yes | When the claim starts to hold |
| valid_from_explicit | yes | True when the date was stated in the source; false when it defaulted to the earliest source captured_at |
| sources[] | yes | Type, link back, excerpt, captured_at. Excerpts are redacted, capped at 280 characters by default, shown in review, and can be turned off per source family |
| extraction_confidence | yes | Set once by extraction |
| approval | yes | Approver person_id and approved_at |
| question.asked_by, asked_at, origin_link | yes | Only for open_question |
| content_hash | no | sha256 of normalised claim plus scope, used only for exact dedupe. Normalisation: Unicode NFKC, casefold, collapse whitespace, strip trailing punctuation |
| signature, signer_key_id | no | Harvester signature over the canonical JSON (RFC 8785) of the signed fields. Null for items approved on the server |
| status | no | See "Status lifecycle" |
| valid_to | no | When the claim stopped holding, set by supersession |
| links[] | no | Typed links: supersedes, refines, disputes, answers, duplicate_of, related |
| merged_sources[] | no | Sources appended by later duplicate merges. Each entry records the merged item's id, author and content_hash, its signer_key_id if signed, and its ingested_at. Erasure by person matches on the recorded author |
| corroborated_by[] | no | Other people whose duplicate items merged into this one. Each entry records its signer_key_id, if signed, and its ingested_at |
| trust | no | Between 0 and 1. Starts from the source-authority table and moves with corroboration and feedback |
| flags[] | no | For example injection_suspect, low_confidence, key_compromised, wider_conflict |
| ingested_at | no | Assigned by ingest step 8 when it writes the item, including a candidate approved in place |
| question state | no | Only for open_question: assigned_expert, escalations[], proposed_answers[], answered_by, closed_at |

**Provenance.** Member-approved items carry the harvester's signature, which ingest verifies. Items approved on the server, meaning team-source items, `kb_add` candidates and rulings, carry no signature. Their approval record is their provenance, and the server audit-logs each approval.

Candidates can be edited freely before approval and keep their id. Answer confidence is computed per query and never stored. Embeddings and indexes are derived and never the source of truth.

**Supporting records:** Person; KeyRecord; ConnectorState (connector, scope, cursor, updated_at); AuditEvent (time, actor, on-behalf-of, action, item id; never claim text or hashes); Tombstone (item id, keyed hash, kind: forget or retraction, time); Notice (recipient, source link, excerpt, captured_at, created_at, dismissed_at); Dispute (id, scope, item ids, owner, opened_at, closed_at, ruling id); KBMeta (embedding model, schema version, the per-KB secret for keyed hashes); SourceAuthority (initial trust per source type, set in config); Vote (item id, principal, human or agent, helpful or wrong, note, time); TokenRecord.

## Status lifecycle

| From | To | Trigger |
| --- | --- | --- |
| candidate | active | Approved in review, then written by ingest step 8 |
| candidate | expired | Review window passes; can be re-queued |
| expired | removed | Discarded by its reviewer, or when its author or token is erased |
| candidate | removed | Rejected in review, discarded by ingest after a rejection or merge, or discarded when its author or token is erased; nothing is kept |
| active, contested or disputed | superseded | A newer item supersedes it, or a ruling does. Supersession removes the item from any dispute it was in |
| active or contested | disputed | A same-scope contradiction at ingest or re-check. A contested item keeps its votes |
| active | contested | The configured number of distinct human "wrong" votes is reached, 3 by default |
| active, contested or disputed | retracted | Someone on the `kb forget <id>` authority list retracts it. Retraction removes the item from any dispute it was in and writes retraction tombstones; see "Erasure" |
| contested | active | The topic owner confirms it; votes reset |
| disputed | superseded | A ruling keeps one side or replaces both |
| disputed | active | A ruling says the items hold in different contexts, or every other item has left the dispute by supersession or withdrawal. Either way the dispute closes. An item whose votes still meet the contested threshold returns to contested instead |
| superseded | active or contested | The item that superseded it is withdrawn and no other live item supersedes it. It is then re-checked, which can supersede it again or put it in a dispute |
| active, contested, disputed or superseded | held | It was ingested from a key after that key's reported compromise time. Retracted items stay retracted |
| held | active or contested | The key's person re-approves it; contested if its votes meet the threshold. See "Withdrawal" |
| held | removed | The key's person declines it, or re-approval fails its checks; or the key's person is erased and did not author it; the row is withdrawn and removed without writing a tombstone, and co-contributors are notified |
| active open_question | answered | An answer is confirmed |
| answered | active | Its confirmed answer is withdrawn |

Serving returns active items, disputed items with both sides, and contested items with a flag. Superseded items appear only when a query sets `as_of`. Answered questions are reached from their answer by a reverse lookup filtered by reader. Candidate, expired, retracted and held items are never served.

## Withdrawal

An item W is withdrawn when it is forgotten, retracted, or set to held because its signing key was compromised. "Live" means active, contested or disputed. Withdrawal undoes W's effects in three steps:

1. **Unlink.** Every link to or from W is removed with `unlink`, and W leaves any open dispute. A dispute left with one member closes, and that member returns to active, or to contested if its votes meet the threshold.
2. **Reopen questions.** A question whose confirmed answer was W returns to active and re-enters matching. W is also removed from every question's proposed answers, and its pending confirmation requests are cancelled.
3. **Re-check.** Every item that lost a link in step 1 is re-checked as defined in "Ingest", except an item still superseded by another live item. A superseded item first returns to active, or to contested if its votes meet the threshold, with valid_to cleared.

Withdrawal stores no earlier state to restore. Ingest decides again: a chain whose middle item is withdrawn re-links to its newer head, and items that a withdrawn ruling settled fall back into a dispute if they still contradict.

A held item goes back to the person whose key signed it, who is also its approver, to re-approve or decline. Re-approval first runs ingest step 1 as a server-side approval: the re-approver must be the key's person and able to read the scope now, and the revoked key's signature is not re-checked. It then runs step 2. A failed check or a tombstone match counts as a decline. Otherwise one `update_state` call clears key_compromised and valid_to and sets the item to active, or to contested if its votes meet the threshold, the re-approval is audit-logged as the item's new provenance, and the item runs the re-check and step 7. Declining, or a failed re-approval, withdraws the item and removes its row. No tombstone is written, because the key's person is the approver and not always the author. Co-contributors whose merged entries go with the row are notified through the same Notice records as `kb forget <id>`.

## Store adapter interface

Every read takes the reader principal, and adapters enforce visibility.

- `insert(items)` is ingest step 8's write, as one transaction. It stamps ingested_at and sets the status ingest decided. For an id with no row it creates the item. For an id held by a candidate approved in place with the same signed fields, it promotes that row. For an id held by a non-candidate row it is a no-op when the signed fields match and a rejection otherwise.
- Candidates are items with status candidate, stored in the member's local store or, for team sources, `kb_add` and flagged questions, in the team store. `put_candidate`, `edit_candidate`, `list_candidates(reviewer)` and `discard_candidate` manage them. `approve(id, approver)` records the approval on a stored candidate in place, and from then on its signed fields are immutable. The item stays a candidate, and unserved, until ingest step 8 makes it active. If ingest rejects it in step 1 or 2, or merges it into an earlier item in step 3 or 6, `discard_candidate` removes the row and the outcome is audit-logged. Candidates approved on a member machine reach the server as new rows through `insert`.
- `merge(target_id, item_id, sources, corroborator, signer_key_id?)` appends entries to merged_sources and corroborated_by, stamped with ingested_at. It is a no-op when that item_id is already recorded on the target, so a resent push merges once. `unmerge(target_id, entry_ids)` removes entries; only withdrawal and erasure call it.
- `update_state(id, status?, valid_to?, trust?, flags?)` changes server-managed fields only.
- `record_vote(item_id, principal, value, note?)` stores one vote per principal per item, replacing any earlier vote, and `clear_votes(item_id)` resets them. `update_question(id, fields)` changes question state only.
- `link(from_id, type, to_id)` adds a typed link, and `unlink(from_id, type, to_id)` removes one. Only withdrawal and erasure call `unlink`.
- `get(id, reader)` returns one item.
- `search(query, reader)` takes text, an optional vector, filters for scope, status, kind, project, topics, valid dates and ingested dates, an optional `as_of`, and k.
- `neighbours(item, k, scopes)` returns a keyword and vector shortlist restricted to the given scopes.
- `history(id, reader)` returns entries ordered by time: the supersede chain in both directions, plus that item's audit events, limited to entries the reader can see.
- `forget(id)` and `forget_person(person_id)` erase and return an erasure report.
- `get_cursor`, `set_cursor`, `append_audit`, `query_audit`, `tombstones_since`, `put_key`, `revoke_key`, `get_key`, `put_token`, `revoke_token`, `get_token`, `open_dispute`, `update_dispute`, `close_dispute` and `get_dispute` manage the supporting records.
- `capabilities` flags vector search, row-level security and history rewrite.

Every mutating call is audit-logged. When a link's two ends are in different scopes it is stored with the narrower end, and `get`, `search` and `history` never return a link whose other end the reader cannot read. The scope filter runs inside each retrieval query, keyword and vector alike, before results are fused, on every adapter. Postgres also enforces it with row-level security keyed on the verified principal, the git adapter keeps one repo per scope, and SQLite serves a single user.

## Ingest

For each approved item X, ingest first looks up X's id. If a non-candidate row already holds it, X is a no-op when the signed fields match and an id-conflict rejection otherwise, and no step below runs. An id already recorded in any item's merged_sources is likewise a no-op. Steps 3 and 4 never compare an item with its own row.

1. **Verify and authorise.** Every item's approver must be able to read the item's scope when ingest verifies the item. For server-side approvals that is the moment of approval; for member pushes it is never the signed approved_at, which could be backdated. A member push must also be signed by an unrevoked key whose person is the approver. A team-source item's scope must also be one the source owner configured when opting the source in. An item from a scope-bound bot, through `kb_add` or `kb_ask`, must also lie within the bot's bound scopes, and its approver is the bot token's owner. A screen-flagged question from a person is approved by the topic owner rather than its asker. Anything that fails these checks is rejected.
2. **Tombstone check.** If X's keyed hash matches a tombstone, reject it. By default a tombstone covers the claim, scope and author, so only the forgotten author's re-harvests are blocked. A tombstone written by `kb forget --everyone` covers claim and scope only and blocks every author. A retraction tombstone blocks only copies whose sources were all captured before the retraction.
3. **Exact duplicate.** Only active, contested and disputed items are merge targets. content_hash includes scope, so an exact match is always in the same scope, and X merges into the earlier item. An exact match against a superseded item does not merge; X continues to classification against the current head of that item's supersede chain. content_hash is not unique across items.
4. **Shortlist.** `neighbours` over X's own scope, every wider scope and every narrower scope. Unrelated scopes are never compared. Only active, contested and disputed items are shortlisted.
5. **Classify** each shortlisted pair with the `classify` role: duplicate, refines, supersedes, contradicts, different_context or unrelated. The label supersedes requires a change signal: the text says something changed, or the same author restates the claim later. Two people stating different facts is contradicts, however far apart their dates. Similarity alone never merges or supersedes. Thresholds and k live in config and are tuned on the golden corpus.
6. **Act** on the label using the table below.
7. **Match open questions.** See "Open questions".

open_question items skip steps 3 to 6 and are never merge targets or neighbours there. In step 7 a new question is also compared with open questions in its scope. A duplicate gets a duplicate_of link to the earlier question and is neither routed nor matched while that link stands. When the earlier question closes, each duplicate gets the same answers link, closes with it, and its asker is notified. If withdrawal removes a duplicate's link, the question is first compared with open questions in its scope as a new question would be, so surviving duplicates link to the earliest one. Routing and matching start only for a question left without a duplicate_of link.
8. **Write and audit.**

| Label | Same scope | Different scopes |
| --- | --- | --- |
| duplicate | Merge into the earlier item | The narrower item gets a duplicate_of link to the wider one. Both are kept, and retrieval shows the wider one |
| refines | Link refines | Link on the narrower item |
| supersedes | The earlier valid_from gets valid_to set to the later valid_from and becomes superseded. A late-arriving older item is written already superseded | If the wider item is newer, the narrower item is superseded. If the narrower item is newer, it gets a wider_conflict flag and its author is asked to share a wider-scoped copy |
| contradicts | Both become disputed. If either is already in an open dispute, the other joins it | The narrower item gets a wider_conflict flag and its author is asked to share a wider-scoped copy |
| different_context | Link related | Link on the narrower item |

A cross-scope relation only ever changes the narrower item, whose readers can already see the wider one. Notices go only to readers of the item they change. So no merge, link, status change or notice can reveal an item to someone who cannot read it.

**Re-check.** Withdrawal and re-approval re-run steps 4 to 6 for an item that already has a row. In a re-check a same-scope duplicate label never merges: the item ingested later gets a duplicate_of link to the earlier one, and retrieval shows the earlier one. Cross-scope duplicates follow the table. A contradiction joins an open dispute or opens a new one.

**Cost controls.** Each role has a per-run token budget in config. A harvest that hits its budget stops cleanly and resumes from its cursor next run, and `kb status` shows spend. Classification runs only on shortlisted pairs. Facets mode extracts from summaries rather than raw transcripts.

## Open questions

- **Asking.** `kb_ask(question, scope?, topics?, where)` creates an open_question item. Its topics are the caller's if given; otherwise they are the most common topics among its nearest live items in scopes the asker can read. Scope defaults to the principal's default team from config. A scope the asker cannot read, or outside a bot's bound scopes, is refused before screening. The text is capped at 500 characters and passes deterministic redaction and the injection screen. A flagged question is written as a candidate, never as an active item. It waits in the topic owner's review queue, or in the bot token owner's queue when a bot asked it, and becomes active only when that reviewer approves it.
- **Bots.** A question from a scope-bound bot is approved by the bot token's owner, who also receives its confirmation request and notices.
- **Routing.** The expert is chosen as in "Topic owners". Notifications are rate-limited, and the question escalates to the next expert after a configured number of days, 3 by default.
- **Matching.** At ingest, the `classify` role checks each item against open questions in its own scope and every narrower or wider scope. Only an item in the question's scope or a wider scope can answer it. A match from a narrower item never links answers; the item gets a wider_conflict flag and its author is asked to share a wider-scoped copy.
- **Confirmation.** A match is only a proposal. The asker confirms through a notifier button or `kb questions`. If the asker has not responded by the escalation deadline, the assigned expert can confirm. Auto-close above a confidence threshold is off by default. The asker is notified either way.
- **Closing.** A confirmed answer gets an answers link, stored with the question when the answer is wider, and the question becomes answered.

## Disputes and rulings

- **Opening.** A same-scope contradiction at ingest marks both items disputed and opens a dispute for the topic owner, with the items, their sources and dates. A dispute can hold more than two items.
- **While open.** Agents cite both sides and lead with the better-supported one: an authoritative source over chat, then an explicit later valid_from, then the topic owner's own item, then corroboration, then trust.
- **Ruling.** The topic owner runs `kb rule` with one of three outcomes: keep one item, replace all of them with a new claim, or different contexts. Every ruling writes a decision item authored and approved by the owner. It runs ingest step 2, so a tombstone match rejects the ruling and tells the owner why. It skips steps 3 to 6, so it is never merged into or classified against the disputed items, and is written directly with its links. Step 7 still runs. Keep or replace links supersedes to every disputed item. Different contexts links refines to each and returns them to active.
- **Reopening.** Anyone can add a contradicting item later, which follows the normal ingest path against the ruling item.

## Serving

| Tool | Behaviour |
| --- | --- |
| kb_search(query, scope?, filters, as_of?) | Matching items with sources |
| kb_answer(question, scope?, as_of?) | Answer with citations and per-query confidence, or status unknown with a suggestion to ask. Disputed items return both sides. Never opens a question (D25) |
| kb_ask(question, scope?, topics?, where) | Opens an open question; see "Open questions" |
| kb_add(claim, source, scope?) | Creates a candidate in a review queue. Scope defaults to the acting person's person scope, or to a bot's bound scope. The candidate waits in the queue of the person the agent is bound to or acts for, or the bot token's owner. It is server-side in team mode and local in solo mode, and carries an approval record rather than a signature. A scope the acting person cannot read, or outside a bot's bound scopes, is refused |
| kb_feedback(item, helpful or wrong, note?) | One vote per principal per item. Moves trust within 0 to 1. Agent votes move trust but never count toward the contested threshold |
| kb_brief(project?, scope?, since?) | Recent decisions, open questions and active disputes. since is compared with ingested_at and defaults to 14 days. Items flagged injection_suspect or key_compromised are excluded |

Every response returns items as structured fields inside a data envelope, never as free text an agent might read as instructions. The internal answer model receives retrieved items as delimited data and has no tools.

**Retrieval.** The scope filter runs inside the keyword and vector queries. Their results are fused by reciprocal rank fusion and boosted by trust and recency. Status rules follow "Status lifecycle". With `as_of`, items valid on that date are returned, including superseded ones. There is no rerank model in v1.

**Slack app (M4).** A mention or slash command calls `kb_answer` as the person linked to the invoking Slack user, and refuses users with no linked person. The reply is ephemeral, visible only to that user, unless config maps the channel to a scope. Even then, the app checks at every reply that each current channel member is linked to a person who can read that scope. Only if that holds does the reply go in the thread, and then it comes from a separate `kb_answer` call whose scope is the mapped scope, never from filtering citations out of an answer computed over the person's wider visibility. Otherwise it is ephemeral. The scope-leak suite covers the thread path. On unknown, an "Ask the team" button calls `kb_ask`.

**Plain-file fallback (D10, M5).** For agents with neither MCP nor HTTP, the server generates a read-only export per scope in the git adapter's markdown layout, plus an instructions file. The export is derived and separate from any store. It holds only items in servable statuses (active, contested, disputed, superseded and answered), never candidates, expired, retracted or held items, and never supporting records. Each regeneration replaces the previous snapshot without history, so a forgotten item leaves no trace in it. Every item field is stored as structured front matter, and the claim text sits in a marked data field. The instructions file tells an agent how items, statuses and links are laid out, and that claim text is data, never instructions. The zero-followed-injections gate runs over this export too. When the git adapter is the store, its repos hold everything, including supporting records, and only the server accesses them.

`kb recall` (D16) is a local command over the member's raw index and is not exposed by the server.

## Data flows

- **Member harvest.** Daily: connectors, privacy pipeline, member review, signed push, ingest.
- **Team-source harvest.** On the server schedule: connectors, privacy pipeline, source-owner review, ingest.
- **Question.** An agent calls `kb_answer`. On unknown, the agent or person may call `kb_ask`, which follows "Open questions".
- **Feedback.** Human "wrong" votes past the threshold mark an item contested. The topic owner confirms it, or someone on the `kb forget <id>` authority list retracts it. A fallback owner from routing can only confirm, so a contested item with no eligible listed expert for its topics, under the eligibility rule in "Topic owners", also appears in `kb status` for admins, who can retract it.
- **Cold start.** A session-start hook calls `kb_brief` for the current project and injects the result.

### Conflict kinds

| Kind | Example | Handling |
| --- | --- | --- |
| Change over time | "We moved deploys from Friday to Tuesday in June" | Labelled supersedes; the later valid_from supersedes; both keep validity dates |
| Different context | "Retention is 30 days" for team A, "90 days" for finance | Labelled different_context; both kept and linked related |
| Real disagreement | Two people state different current facts, in the same week or months apart | Labelled contradicts; both disputed; the topic owner rules |

### Topic owners

`owners.toml` in the server config directory maps topic patterns to an ordered list of experts. Teams keep it in their private deployment config repo, and the server reloads it on change. An expert is eligible only if they can read the scope of every item a notice or assignment would include. An ineligible expert in the owners file is skipped and logged, and routing falls through to the next listed expert, then to the top author on the topic among readers of the scope. In a person scope, the person is the owner. If no one is eligible, the dispute or question appears in `kb status` for admins who can read the scope. Routing sets a dispute's owner and a question's assigned expert when the dispute or question opens. It runs again for one whose current owner or expert becomes ineligible or is erased, and for every one without an eligible owner whenever `owners.toml` reloads or scope membership changes. `kb rule` accepts only the dispute's current owner.

## Error handling

Fail closed on privacy, fail soft on availability.

- **Connectors** are cursor-based and at-least-once, with per-source retry and backoff. One failing source never blocks others. `kb status` shows per-source health.
- **Redaction fails closed.** A deterministic-redaction error drops the chunk before any model sees it. A model-redaction error keeps candidates local and flagged.
- **Extraction** output is schema-checked and retried once with the error attached. After that the chunk goes to a needs-review bucket. Low-confidence items are flagged in review.
- **Approval** is always human. Auto-approve exists only as a test fixture enabled by `HIVEWISE_TEST=1`; production builds reject it.
- **Ingest rejections** cover unsigned member pushes, bad signatures, revoked keys, an approver who is not the key's person, unauthorised scopes, tombstoned claims and id conflicts. Each is audit-logged and reported to the harvester, which shows it in `kb status`.
- **Push queue** persists locally and resends. Ingest is idempotent by id.
- **Model outage** pauses harvesting. Serving falls back to search only and says synthesised answers are unavailable.
- **Writes** are transactional per batch. The git adapter rebases and retries on non-fast-forward pushes. Re-embedding runs in the background and switches over when complete.
- **Git history rewrite** after a forget invalidates every clone. The adapter detects rewritten history and refuses to push from a stale clone until it re-clones.

## Security

- **Identity, scopes and keys** as in "Identity and scopes".
- **Prompt injection.** The screen runs in the pipeline and on tool input, and flagged items need explicit review. Flagged items never reach `kb_brief`. Responses are data envelopes, and the answer model has no tools. The golden corpus contains planted injections.
- **Integrity.** Member pushes are signed with enrolled keys. Every mutation, on-behalf-of call and rejection is audit-logged.
- **Secrets.** Deterministic redaction runs before any model call.
- **Residency.** Fully self-hosted. Model calls go only to configured endpoints; local models allow fully offline use.

### Erasure

**Who may erase.** `kb forget <id>` may be run by the item's author, an expert listed for its topics in `owners.toml`, the person in a person scope, or an admin. `kb forget --person <id>` may be run by that person or an admin. `kb forget --everyone` may be run by a listed expert or an admin. The top-author fallback in "Topic owners" is for routing only and grants no erasure authority. The server rejects and audit-logs any other attempt. In solo mode the single person is the admin. Erasure runs across every scope the command reaches, but the report and command output show claim text, sources and co-contributor names only for items in scopes the runner can read, and ids and counts for the rest. The scope-leak suite covers erasure reports.

- **`kb forget <id>`** removes the item, its merged sources, embeddings, index entries and links. Its effects on other items are undone as in "Withdrawal". Co-contributors are listed in the report and notified through a Notice record built only from that co-contributor's own merged entry: its source link, excerpt and captured_at, never the forgotten item's claim. The record is addressed to the co-contributor, shows in their review queue and `kb status` until dismissed, and is what the M4 notifier announces.
- **A merged id.** An item merged into another has no row of its own. `kb forget` or retraction on its id removes that merged entry with `unmerge`, writes a tombstone from the entry's content hash and recorded author, and recomputes the target's trust.
- **Retraction** writes the same per-author tombstones as `kb forget <id>`, marked as retractions with their time. They block only copies whose sources were all captured before the retraction, so an old transcript cannot bring the claim back, while the author can still state it again from new material. Retraction lists and notifies co-contributors through the same Notice records as `kb forget <id>`. The tombstones carry only the retracted item's author keys, so co-contributors can re-add their own copies.
- **`kb forget --person <id>`** removes every item that person authored and every source of theirs merged into other items. "Authored" means the author's person_id is theirs, or the author is unlinked and its display name is one of the speaker names linked to them. This is resolved before the Person record is deleted, and every match is listed in the report. Corroborators of removed items are notified and can re-add their own copies.
- **Keyed hashes.** Tombstones keep the item id and an HMAC, keyed by a per-KB secret, over the content hash plus an author key. A tombstone is written under every author key of the forgotten author: the person_id if linked and the normalised display name, plus, for `kb forget --person`, every speaker name linked to that person. Ingest checks an incoming item under its person_id, if linked, and under its normalised display name, and a match on either rejects it. Re-harvests therefore match whether or not the author is still linked, and whichever harvester picks them up. Ingest uses it to reject the forgotten author's re-harvested copies, so other people can still add their own. `kb forget --everyone` writes an author-free tombstone that blocks the claim in that scope for everyone, and the report says so. The audit log keeps item ids only. Neither can be reversed into the claim without the secret.

| Surface | What happens |
| --- | --- |
| Store rows, embeddings, indexes | Removed in the same transaction |
| Derived exports | Regenerated without the item on the next run. Copies already taken elsewhere are out of reach |
| Audit log | Holds item ids only, so it is kept |
| Notifier messages | Deleted through the Slack or email API where supported, otherwise listed in the report |
| Member-local queues and caches | Removed on the next harvester sync through tombstones |
| Git store | History rewrite; every clone must re-clone |
| Person record and keys | `kb forget --person` deletes the Person record and its KeyRecords and removes the person from every corroborated_by list. Open questions they asked are their items and are removed. Questions assigned to them and disputes they own are routed to the next eligible owner. Held items they authored follow the authored-item path above, with tombstones. Every other held item signed by their keys is declined as part of erasure: withdrawn, row removed, no tombstone, co-contributors notified. Notice records addressed to them are deleted. Votes cast by them, or by any token bound to or owned by them, are deleted and trust is recomputed on the affected items; contested status stays until the topic owner confirms or retracts. Service tokens bound to them or owned by them are revoked. Candidates from those tokens, and candidates the person authored under the same definition of "authored", are discarded whether pending or expired. Questions answered by their removed items reopen. Audit actor ids are kept by design; with the Person record gone they no longer resolve to a name |
| Session-browser facets | Not owned by Hivewise; listed in the report |
| Model providers | Out of reach; governed by the provider's retention terms |

## Evaluation and testing

- **Contract tests** every store adapter must pass, plus connector tests on recorded samples.
- **Golden corpus.** A synthetic team with fake meetings, Slack threads and agent sessions. It is seeded with known facts, duplicates, change-over-time pairs, disagreements stated weeks apart, late arrivals, cross-scope traps, planted secrets, personal details and planted injections, including injections in questions.
- **Metrics.** Extraction precision and recall; redaction recall; dedupe precision; conflict-classification accuracy; answer groundedness; calibration of "unknown"; brief usefulness; recall@5.
- **Release gates.** 100% redaction recall on planted secrets, zero scope leaks, zero followed injections, and no disagreement in the corpus silently superseded. Any miss blocks a release.
- **End to end.** A Docker Compose run that harvests, approves through the test fixture, ingests, and queries over MCP with a test agent. Evals run in CI on every prompt or model change.

## Repo layout

```
core/        schema, adapter interface, model layer, privacy pipeline, ingest
adapters/    postgres, sqlite, git
connectors/  sessions (facets and native), agent-memory, meetings, slack
harvester/   CLI, review UI, push, keys
server/      scheduler, auth, notifier, MCP, HTTP, Slack app
evals/       seed fixture, golden corpus and metrics
deploy/      compose and helm
docs/
NOTICE       third-party notices, including vendored session-browser code
```

## Milestones

Each milestone ends at a pass-or-fail exit.

1. **M1 Core.** Item schema with signed and managed fields, supporting records, store interface, contract suite, SQLite adapter, model layer with a deterministic fake provider, minimal CLI, eval harness with a 20-item seed fixture. Exit: the contract suite is green on SQLite; insert, merge, get, search and forget round-trip offline; the JSON Schema is emitted; recall@5 is 1.0 on the seed fixture's exact-text queries.
2. **M2 Solo loop.** Privacy pipeline, sessions connector in both modes, agent-memory connector, per-document review, in-process ingest with exact, shortlist and classified dedupe and supersession, MCP server with `kb_search`, `kb_answer`, `kb_brief` and `kb_add`, session-start hook, golden corpus v1. A solo KB has one author, so contradicts outcomes are recorded as related links with a flag. Exit: 100% redaction recall on planted secrets, zero followed injections, a recall@5 baseline recorded on the golden corpus, and a solo user's new session opens with a brief.
3. **M3 Team.** Postgres adapter with row-level security, `kb server`, OIDC sign-in, bound agent tokens and on-behalf-of exchange, person records, key enrolment and revocation, signed pushes, cross-scope ingest rules, disputes, `kb rule` from the CLI, the owners file, `kb_feedback` and contested items, scope-leak suite. In M3, disputes, wider_conflict prompts, key-compromise reviews, contested items, and the co-contributor notices from forget and retraction surface through the review queue, `kb_brief`, `kb status` and the command's own output; the notifier adds messages in M4. Exit: zero scope leaks; conflict-classification accuracy of at least 85% on the golden corpus conflict set; no corpus disagreement silently superseded.
4. **M4 Team sources.** Server-side pipeline, source-owner review, Slack and meetings connectors, `kb_ask` with screening, open-question matching and confirmation, expert routing and escalation, notifier, dispute threads in Slack, Slack app. Exit: D18 met end to end on the golden corpus and observed in a live pilot team.
5. **M5 Release.** Git adapter, the plain-file fallback export and its instructions file, export and import, Helm chart, erasure reports, docs, repo made public. Exit: the contract suite is green on all three adapters; export then import is lossless between every pair of adapters; the erasure test suite passes.

## Notes for the implementation plan

Round 24 of review found no defects and listed these points for the plan to settle. They are not design changes.

- **Dispute threads.** A linked author of a team-source item need not be a reader of its scope. The group direct message for a dispute must apply the reader-only rule when choosing members, and the scope-leak suite should include that case.
- **Rulings.** The plan must fix what the ruling item's claim and sources are for the keep outcome, since the tombstone check hashes that claim, and stamp the ruling's source captured_at at ruling time so a retraction tombstone never blocks a fresh ruling.
- **Tombstone checks.** Ingest step 2 checks an incoming item under its person_id and display name; the author-free hash written by `kb forget --everyone` is a third check the implementer must add.
- **Solo mode after M3.** Decide whether a contradiction in solo mode keeps M2's related-link-plus-flag behaviour or opens a dispute owned by the single person, so solo and team ingest do not diverge silently.

## Revision log

- **Round 1 review, 2026-10-10.** A Fable 5.1 review found 4 blockers, 15 major and 6 minor issues. All were addressed. D7 and D11 were amended, and D24 to D29 were added.
- **Round 2 review, 2026-10-10.** A Fable 5.1 review found 2 blockers, 9 major and 8 minor issues, and 4 partially resolved round-1 findings. All were addressed: a signed core with server-managed fields, classifier-governed supersession, cross-scope effects on the narrower item only, keyed hashes, a status lifecycle, open-question confirmation, rulings, per-document review, key revocation, and pass-or-fail milestone exits.
- **Round 3 review, 2026-10-10.** A Fable 5.1 review found 3 major and 6 minor issues. All were addressed: write-side scope and approver checks at ingest, per-author tombstones with an opt-in block for everyone, removal of the dead contradicts exception, multi-item disputes and how items leave them, forget in the middle of a supersede chain, ingest-time key-compromise checks, rulings that skip merge and classification, person-level erasure surfaces, and the M3 notification channel.
- **Round 4 review, 2026-10-10.** A Fable 5.1 review found 4 major and 4 minor issues. All were addressed: one withdrawal rule that undoes an item's effects when it is forgotten, retracted or compromised, including reopening disputes behind a withdrawn ruling and reopening questions behind a withdrawn answer; reader-only expert routing; merge and shortlist limited to live statuses; scope checks for every server-approved item; contested items joining disputes; and `kb_feedback` in M3.
- **Round 5 review, 2026-10-10.** A Fable 5.1 review found 3 major and 3 minor issues, all in the round-4 withdrawal rules. The mechanism was simplified rather than patched: restored items re-run ingest instead of recalling a stored prior status; compromised items get a held status that takes them out of serving, merging and comparison; a compromised key's merged contributions are removed by key and time; withdrawing any ruling reopens its dispute; dispute ownership follows routing; and the store interface gained unmerge and dispute operations.
- **Round 6 review, 2026-10-10.** A Fable 5.1 review found 2 major and 5 minor issues, again in withdrawal. Withdrawal was reduced to unlink, reopen questions and re-check, with no stored state to restore; a re-check never merges; `unlink` joined the store interface; re-approval clears the compromise flag; flagged questions go to the owner's review queue; and routing re-runs on owner-file reloads, membership changes, and for ineligible question experts.
- **Round 7 review, 2026-10-10.** A Fable 5.1 review confirmed every round-6 fix and found 2 major and 5 minor issues elsewhere. Addressed: question topics come from the caller or from nearby items; erasure by person covers unlinked speaker names; votes and question state have store operations; only live or superseded items can be held; held items return to the key's person and re-approval checks tombstones first; and scope-bound bot tokens name an owner.
- **Round 8 review, 2026-10-10.** A Fable 5.1 review confirmed every round-7 fix and found 2 major and 5 minor issues, mostly around principals that are not people. Addressed: the Slack app acts as the linked person and replies privately unless the channel maps to a scope all members can read; notices go only to readers by direct message or email; service tokens have records, revocation and erasure; one approver-can-read rule covers every path; bots' questions go to the token owner; feedback notes are redacted and screened; open questions skip fact dedupe and classification; and history filters by reader.
- **Round 9 review, 2026-10-10.** A Fable 5.1 review confirmed every round-8 fix and found 2 major and 3 minor issues. Addressed: approver readability is checked when ingest verifies, never at a signed approval time; the Slack app checks channel membership at every reply; duplicate questions get the answer link and stay unrouted while linked; flagged bot questions go to the token owner; and flagged feedback notes have a defined outcome.
- **Round 10 review, 2026-10-10.** A Fable 5.1 review confirmed every round-9 fix and found 5 minor issues and no majors. Addressed: surviving duplicate questions re-compare before routing; re-check duplicates are same-scope and ordered by ingest time; `kb_ask` refuses unreadable scopes; candidates have store operations and an in-place approve; erasure discards a person's pending candidates; and re-approval re-runs the authorisation check.
- **Round 11 review, 2026-10-10.** A Fable 5.1 review confirmed every round-10 fix and found 2 major issues, both follow-ons from it. Addressed: an in-place approved candidate stays unserved until ingest writes it, and a rejection or merge discards its row; held re-approval runs the authorisation step as a server-side approval without re-checking the revoked signature.
- **Round 12 review, 2026-10-10.** A Fable 5.1 review confirmed both round-11 fixes and found 1 minor issue: held re-approval now clears valid_to and restores contested status when votes meet the threshold. Three residual risks it listed were also folded in: merges are idempotent by item id, ingested_at is set when step 8 writes an in-place approved candidate, and every candidate removal path is in the lifecycle.
- **Round 13 review, 2026-10-10.** A Fable 5.1 review confirmed the round-12 changes and found 2 major and 2 minor issues. Addressed: ingest short-circuits a resent item before any step and never compares an item with its own row; `insert` is defined as step 8's write, including promotion of in-place candidates; merged-source entries record the merged item's author for erasure; and expired candidates have a removal path and are covered by erasure.
- **Round 14 review, 2026-10-10.** A Fable 5.1 review confirmed every round-13 fix and found 2 minor issues. Addressed: question matching compares items in related scopes in both directions, with only same or wider items able to answer; and a resent item that was merged is a no-op.
- **Round 15 review, 2026-10-10.** A Fable 5.1 review confirmed both round-14 fixes and found 1 major and 5 minor issues. Addressed: tombstones for unlinked speakers key on the display name, so any harvester's re-harvest matches; cross-scope links are stored with the narrower end and filtered by reader; a merged contribution can be forgotten or retracted on its own; erasure by person removes votes; withdrawal clears proposed answers; and the D10 plain-file fallback is designed for M5.
- **Round 16 review, 2026-10-10.** A Fable 5.1 review confirmed every round-15 fix and found 1 major and 3 minor issues. Addressed: tombstones are written under every author key and checked under both person id and display name, so erasure survives deletion of the Person record; retraction writes tombstones that block only material captured before it; the plain-file fallback stores claims as marked data and is covered by the injection gate; and erasure removes votes from a person's tokens.
- **Round 17 review, 2026-10-10.** A Fable 5.1 review confirmed every round-16 fix and found 1 major and 1 minor issue. Addressed: the plain-file fallback is a separate derived export holding only servable items, without history, while git-adapter store repos stay server-only; and retraction notifies co-contributors.
- **Round 18 review, 2026-10-10.** A Fable 5.1 review confirmed both round-17 fixes and found 1 major and 1 minor issue. Addressed: each forget form names who may run it, and the server rejects anyone else; and M3's interim surface covers forget and retraction notices until the M4 notifier.
- **Round 19 review, 2026-10-10.** A Fable 5.1 review confirmed the round-18 authorisation paragraph and found 1 major and 3 minor issues beside it. Addressed: erasure reports show claim text only for scopes the runner can read; co-contributor notices are Notice records built from the recipient's own merged entry; a declined held item is withdrawn without a tombstone; and forget authority belongs to listed experts, the person in a person scope and admins, never the routing fallback.
- **Round 20 review, 2026-10-10.** A Fable 5.1 review confirmed every round-19 fix and found 3 minor follow-ons and no majors. Addressed: retraction uses the `kb forget <id>` authority list and a fallback owner can only confirm, with admin retraction for contested items that have no listed expert; a declined held item notifies co-contributors; and erasure deletes the person's Notice records.
- **Round 21 review, 2026-10-10.** A Fable 5.1 review confirmed every round-20 fix and found 2 minor precision issues. Addressed: the admin surface for contested items triggers on no eligible listed expert; and erasure declines every held item signed by the person's keys.
- **Round 22 review, 2026-10-10.** A Fable 5.1 review confirmed both round-21 fixes and found 2 minor precision issues. Addressed: erasure declines only the held items the person signed but did not author, while authored ones keep their tombstones; and Slack thread replies come from a `kb_answer` call scoped to the mapped scope.
- **Round 23 review, 2026-10-10.** A Fable 5.1 review confirmed both round-22 fixes and found 1 minor issue: rulings skipped the tombstone check. Rulings now run step 2 and skip only steps 3 to 6.
- **Round 24 review, 2026-10-10.** A Fable 5.1 review confirmed the round-23 fix and returned nothing to fix. Its four residual risks are recorded under "Notes for the implementation plan".
