# Hivewise

Self-hosted team knowledge base harvested from AI sessions, meetings, chat and agent memory, served to any LLM or agent over MCP and HTTP.

Status: M3a Team semantics, on the SQLite store, complete when CI is green. Its 85% conflict-accuracy exit is measured with a real classify model outside CI (see Evals), and the M3a branch records it as not measured, since its build environment had no API key, in [docs/superpowers/followups/2026-10-26-m3a-deferred.md](docs/superpowers/followups/2026-10-26-m3a-deferred.md). Next: M3b, the team server: Postgres with row-level security, `kb server`, OIDC sign-in and agent tokens.

- Design: [docs/superpowers/specs/2026-10-10-hivewise-design.md](docs/superpowers/specs/2026-10-10-hivewise-design.md)
- Licence: Apache-2.0

This repo holds code only. Each team's knowledge lives in its own private store and never enters this repo.

## Harvesting

`kb harvest` reads your Claude Code, Codex, Copilot CLI and OpenCode sessions, those of the CLIs `[harvest.sessions] clis` lists (or session-browser's summaries of them, when session-browser is installed), and your agent memory files. It puts each one through the privacy pipeline (filter, deterministic redaction, injection screen, extraction, model redaction) and queues the claims it finds as candidates. Nothing reaches the knowledge base until you accept it.

A settled transcript whose file has not changed since a run last decided on it is not parsed again, and neither is a settled OpenCode session with no message newer than when a run last decided on it. A session with no typed prompt, such as one driven through the Agent SDK, is harvested from session-browser's summary when there is one, and is otherwise counted as ignored.

- `kb harvest` harvests every enabled source. `--source sessions` or `--source memory` (repeatable) harvests only those, `--limit N` sets the documents per batch, and `--dry-run` runs the pipeline and counts without writing anything.
- `kb review list` expires candidates left unreviewed longer than `review_expiry_days`, then lists the queue, one line per source document, then any expired documents, the feedback notes the screen flagged (see Feedback and contested items) and the notices waiting for you (see Notices), each section only when it has a line.
- `kb review show TARGET` shows one document's candidates and their flags, and under each candidate its source excerpt, topics, project and valid_from. Each piece of item text, and each document's link in the header line `list` and `show` print, prints on one line: line breaks and control characters become spaces, and format characters are dropped. `--json` prints the text as stored. A target is a document key, a document link or an item id.
- `kb review accept TARGET...` approves the candidates, signs each with this device's key, except a claim the MCP `kb_add` tool queued (see Keys), and writes them through ingest. Injection-suspect ones are skipped unless you pass `--include-flagged`. A candidate ingest rejects prints `rejected ID: REASON`.
- `kb review reject ID...` discards candidates.
- `kb review edit ID` rewrites a candidate's `--claim`, `--kind` or `--topic` before you accept it. A new claim and each new topic are masked by the deterministic redaction rules and `[privacy] blocklist`, as harvested text is, each topic kept to one line and dropped when nothing is left of it; if redaction fails the edit is refused with exit 1.
- `kb review requeue TARGET` brings an expired document back into the queue.
- `kb status` shows per-source health, token spend, the queue and every path by which text leaves the machine. After those come, each only when it has something to show: the ingest rejections by reason, the disputes no one is eligible to own, for an admin the contested items no listed expert is eligible for, how many feedback notes the screen flagged, how many notices wait for you and how many held items your keys signed. Before it reports, it routes again any open dispute whose owner is no longer eligible, so it can write.

A candidate can carry three flags:

- `injection_suspect`: its text looked like instructions to an AI. Accepting it needs `--include-flagged`.
- `low_confidence`: the extraction model was less sure than `[harvest] low_confidence`.
- `redaction_unverified`: the model redaction pass failed, ran out of budget or gave an answer that did not check out, so only the deterministic rules masked it.

A kept item can also carry `wider_conflict`: it contradicts, or is newer than and would supersede, an item in a wider scope (see Ingest). `key_compromised` marks an item held because the key that signed it was compromised (see Held items). `disagreement` is the M2 record of a contradiction: no command writes it any more, and the first command after the upgrade turns each live flagged pair into a dispute (see Upgrading from M2b).

In `kb.toml`, `[models.extract]`, `[models.redact]` and `[models.screen]` choose the model for each role (keep `provider = "fake"` to stay offline). `[harvest]` sets chunk size, the confidence threshold and review expiry, and `[harvest.budget_tokens]` caps the tokens each role may spend in one run (extract and screen 200000 each, redact 50000). A document that starts within budget is finished, so a run can overspend by one document, and a `fake` role is never capped. `[harvest.sessions]` holds `clis`, the CLIs whose sessions are harvested (`"claude"`, `"codex"`, `"copilot"` and `"opencode"`; each is opt-in, and a name not in that list is a config error), where each CLI keeps its sessions (`copilot_state_dir` for Copilot CLI, and `opencode_db` for OpenCode's database, which is only ever opened read-only), where session-browser lives and how long a session must settle. `[harvest.memory]` lists the memory roots, and `[privacy] blocklist` lists the words always redacted.

Upgrading from M2a: `kb init` now writes `clis = ["claude", "codex", "copilot", "opencode"]`, but a `kb.toml` without `clis`, as every M2a one is, harvests Claude Code and Codex only, as it did before. Add the `clis` line under `[harvest.sessions]`, with the CLIs you want, to harvest Copilot CLI or OpenCode sessions too.

## Ingest

`kb review accept` and `kb add` write each approved candidate through ingest. `kb add CLAIM` first masks the claim, each `--topic`, the `--source-link` and a `--project` you give by the deterministic redaction rules and `[privacy] blocklist`, so the classify model and the embedder never see what they mask, and stores them masked, each but the claim as one line: a topic left empty is dropped, an empty link exits 1, and an empty project is stored as none. A project given as a git remote is normalised before it is masked, so its user part is dropped rather than masked. If redaction fails, `kb add` writes nothing and exits 1. A claim already kept in the scope with the same text, ignoring case, spacing and trailing punctuation, is not added again: `kb add` prints `already present: ID` and writes nothing, and `kb review accept` merges the candidate into that item.

Ingest first verifies each candidate's signature and approver (see Keys), then checks the tombstones: a claim `kb forget` forgot is blocked for its author, or for every author after `--everyone`, and one `kb retract` retracted is blocked for its author only when every source of the copy was captured before the retraction. `kb review accept` prints `blocked ID` for a blocked candidate, and `kb add` exits 2. Otherwise ingest shortlists up to `[ingest] shortlist_k` (10) similar live items in the candidate's own scope and in every wider and narrower one, never in an unrelated scope such as another team's, and the `classify` role, set by `[models.classify]`, labels the candidate against each in turn. In the candidate's own scope:

- `duplicate`: the candidate merges into that item, and no further pair is classified.
- `supersedes`: the claim with the later valid_from supersedes the other, which stays as superseded, valid until the newer one's valid_from, and leaves any open dispute it was in. The classifier answers it only on a change signal: a claim says something changed or, outside a person scope, the same author restates the claim later. In a person scope, such as a solo knowledge base, one person states every claim, so only a claim saying something changed counts, and two different claims are `contradicts`.
- `contradicts`: both become `disputed`, in the open dispute either is already in or in a new one for the topic owner (see Disputes and `kb rule`). Nothing is superseded: a contradiction is recorded for its owner to rule on, never settled by ingest.
- `refines`: the candidate links `refines` to the item.
- `different_context`: the candidate links `related` to the item.
- `unrelated`: nothing. The offline classifier (`provider = "fake"`) calls every pair unrelated.

Across scopes only the narrower item of the pair changes, and any link is stored on it, pointing at the wider item, which every reader of the narrower one can read. Nothing is written to the wider item, and no dispute opens:

- `duplicate`: the narrower item links `duplicate_of` to the wider one, and both are kept. A search, answer or brief that finds both shows only the wider one.
- `refines`: a link on the narrower item, `refines` when it is the candidate and `refined_by` when the wider candidate refines it.
- `supersedes`, with the wider item strictly newer: the narrower item is superseded and links `superseded_by` to the wider one.
- `supersedes` with the narrower item newer or as new, and `contradicts`: the narrower item is flagged `wider_conflict`, and its author, when they can read its scope, gets a `wider_conflict` notice asking for a wider-scoped copy (see Notices).
- `different_context`: the narrower item links `related` to the wider one.

Solo mode after M3, the spec's open decision, is settled: a contradiction in the `[solo] scope` opens a dispute the single person owns, exactly as in a team scope, so solo and team ingest share one path and `kb disputes`, `kb rule` and `kb confirm` work the same for a solo user. M2 recorded it as a `related` pair flagged `disagreement`; that flag is no longer written.

`[harvest.budget_tokens] classify` (200000) caps the classify tokens of one `kb review accept` or `kb add` run, and its spend shows in `kb status`. When it is spent, the command prints `stopped: budget:classify`, and the candidate in flight and the rest stay approved and pending write until a later `kb review accept` writes them. With a classify model that is not `fake`, `kb status` lists "claims, projects and dates are sent to HOST for classification" among the paths text leaves the machine.

## Team: people and scopes

Every command runs as the `[solo]` person (`[solo] person_id`, `solo` by default), whom the store keeps as a person record: a display name, the teams they belong to, their org and whether they are an admin. `kb add`, `kb review accept`, `kb key list`, `kb key revoke`, `kb disputes`, `kb rule`, `kb feedback`, `kb confirm`, `kb retract`, `kb forget`, `kb status`, `kb review reapprove`, `kb review decline`, `kb review dismiss` and the first MCP `kb_feedback` call upsert that record from `[solo]`: it is first written as an admin and a member of the `[solo] scope`'s team or org, and later rewritten only to take `[solo] display_name` or a team or org of the `[solo] scope` it lacks. In solo mode the single person is the admin. The CLI writes no other person in M3a; team members arrive with `kb server` in M3b. Every rule below is nonetheless the team rule, checked in core against the stored person records, never only in the CLI.

Scopes are `person:<id>`, `team:<id>` and `org:<id>`. A person reads their own person scope, every team they belong to and their org, and the `[solo]` person also reads the `[solo] scope`. An org is wider than its teams, and both are wider than their members' person scopes. Two scopes neither of which is wider than the other, such as two teams, are unrelated: ingest never compares their items. A dispute's members, `kb_answer`'s sides of a dispute and every notice reach only people who can read every item they name.

`owners.toml`, beside `kb.toml`, lists each topic's experts in order; without it no expert is listed. Each entry's `topic` is a glob matched against an item's topics, ignoring case:

```toml
[[owners]]
topic = "deploy*"
experts = ["solo"]
```

Routing finds a dispute's owner, and a contested item's topic owner, from the items' topics in their scope. In a person scope it is that person. In any other scope it is the first listed expert who can read every item involved (each one skipped is audited `expert_skipped`), else the scope's sole reader, else the reader with the most live items in the scope on those topics; else no one, and `kb status` lists the dispute. `kb disputes`, `kb rule` and `kb status` first route again every open dispute whose owner is none, unknown or no longer a reader of its scope. Routing grants no right to erase: see Retraction and forget.

## Keys

`kb init` creates `kb.toml`, an empty SQLite store and this device's Ed25519 signing key, in `device.key` beside `kb.toml` (PEM, mode 0600), enrolled for the `[solo]` person under `[solo] device_label` (`kb-cli` by default). The private key lives only in that file: it is never printed, logged or stored in the database, which keeps only the key's id and public key.

`kb add` and `kb review accept` sign each approved candidate's signed fields with that key before ingest, and ingest verifies the push: it rejects one that is `unsigned`, signed by an `unknown_key` or a `revoked_key`, signed by a key whose person is not the approver (`approver_not_key_person`) or whose signature does not hold (`bad_signature`), and any item whose approver cannot read its scope now (`approver_cannot_read_scope`), whatever approval time it was signed with. Each rejection is audited `reject_<reason>` and counted in `kb status`. A ruling is an approval the dispute's owner makes in the store, and carries no signature; re-approving a held item adds none either (see Held items). A claim the MCP `kb_add` tool queued is written by `kb review accept` with its approval record and no signature, and ingest checks that its approver is a known person who can read its scope.

- `kb key list` (`--json`) lists your keys: id, device label, when each was enrolled and revoked, and the time it was compromised since. It creates and enrols this device's key first when it needs one.
- `kb key revoke KEY_ID` revokes a key of yours (an admin may revoke anyone's), and ingest refuses what it signs from then on; anyone else gets `not allowed: not the key's person or an admin`, audited `refused_revoke`. `--reason TEXT` is stored as the deterministic redaction rules and `[privacy] blocklist` leave it, as one line. `--compromised-since TIME`, a time with a UTC offset such as `2026-10-27T09:00:00+00:00` (any other time exits 2 before anything is written), also holds every item the key signed that was ingested after that time (see Held items) and removes every entry it merged into another item since then, recomputing that item's trust. Ingest time decides, never the signed approval time, which could be backdated. The earliest time ever given for a key is the one that counts, and a rerun completes the holds an earlier run left undone. It prints `revoked KEY_ID; held N items, removed M merged entries`.

When `device.key` holds a revoked key, or one enrolled for a person other than the `[solo]` one (after a `[solo] person_id` edit), the next `kb add`, `kb review accept` or `kb key list` moves it aside as `device.key.revoked-<key id>`, enrols a fresh key in its place and says so on stderr. A `device.key` that cannot be read stops the command, naming only the path and the error type.

## Disputes and `kb rule`

A same-scope contradiction makes both items `disputed` and opens a dispute for the topic owner (see Team: people and scopes), or joins the open dispute either item is already in, so a dispute can hold more than two items. A contested item that joins keeps its votes. Superseding or withdrawing a member takes it out of its dispute, and a dispute left with one member closes unruled: that member returns to active, or to contested if its votes still meet the threshold.

- `kb disputes` (`--json`) lists the open disputes you can read: each one's id, scope and owner (`(none eligible)` when routing finds no one), then a line per member with its id, status, valid_from date (followed by `explicit` when the claim stated it), first source's type and link, and claim. A member no longer stored shows as `(missing)`.
- `kb rule DISPUTE_ID` settles a dispute you own with exactly one outcome: `--keep ITEM_ID` keeps that member's claim, `--replace CLAIM` replaces every member with one claim, and `--contexts CLAIM` rules that the members hold in different contexts, as the claim says. Only the dispute's current owner, while they can read its scope, may rule; anyone else gets `not allowed: not the dispute's owner`, exit 1, audited `refused_rule`.

The ruling is a `decision` item in the dispute's scope, on every member's topics, written and approved by the owner with `kb-rule` as its harvester id, and its one source is the ruling itself (`dispute://<dispute id>`, type `ruling`), captured at ruling time, so it starts at the `ruling` source authority's trust (0.9 by default). A claim you give is masked by the deterministic redaction rules and `[privacy] blocklist`. The ruling is never merged into or classified against the members, and is written with its links in one transaction: `--keep` and `--replace` supersede every member, and `--contexts` links `refines` to each and returns it to active, or to contested if its votes meet the threshold. The dispute closes with the ruling, and the command prints `ruled DISPUTE_ID: OUTCOME, ruling RULING_ID, superseded N`. A claim a forget tombstone blocks (a `kb forget --everyone`, or your own forget of the same claim) writes nothing, prints why on stderr and exits 2, and each member is audited `reject_tombstone`. A retraction tombstone never blocks a ruling, whose source is captured after it. A `--keep` id outside the dispute, or an empty claim, exits 2.

Anyone can add a contradicting claim later, and it goes through ingest against the ruling like any other. Retracting or forgetting a ruling restores the members it superseded and re-checks them, so they fall back into a dispute if they still contradict.

## Feedback and contested items

`kb feedback ITEM_ID helpful` or `kb feedback ITEM_ID wrong` votes on a live item as you, and the MCP `kb_feedback` tool votes as your agent (`agent:<person id>`). Each voter has one vote per item, and a later one replaces it. Each vote recomputes the item's trust from the record: it starts at its first source's type's authority (`[ingest.source_authority]`: session and memory 0.5, manual 0.6, meeting 0.7, slack 0.4, ruling 0.9, any other type 0.5), each person who corroborated it by stating it too adds 0.1, up to 0.3, a person's helpful vote adds 0.1 and wrong takes 0.15, and an agent's adds 0.03 and takes 0.05, within 0 to 1. `--note TEXT` is stored as the deterministic redaction rules and `[privacy] blocklist` leave it, cut to 500 characters, and screened. A flagged note is kept with its vote as `injection_suspect`, shown only in `kb review list` and counted in `kb status`, and the vote still counts. An item you cannot read is `not found`, as an absent one is, so the refusal reveals nothing, and the attempt is audited `refused_feedback`. It prints `voted ITEM_ID: VALUE, trust T, STATUS`.

Once the "wrong" votes of `[ingest] contested_threshold` (3) distinct people are on an active item, it becomes `contested`, is still served with that status, and its topic owner gets a `contested` notice. An agent's vote moves trust but never counts toward the threshold. The topic owner runs `kb confirm ITEM_ID` to return it to active with its votes reset, which dismisses its `contested` notices; anyone else gets `not allowed: not the item's topic owner`, audited `refused_confirm`. Or someone who may erase it retracts it. A contested item for whose topics owners.toml lists no expert who can read its scope is listed in `kb status` for an admin, who can retract it, since routing's fallback owner can only confirm.

## Retraction and forget

`kb retract ITEM_ID` takes a live item out of serving: it becomes `retracted`, and a retraction tombstone under each of its author's identities blocks a copy of theirs whose every source was captured before then, so an old transcript cannot bring it back while its author can still state it again from new material. Co-contributors can still add their own copies. `kb forget ITEM_ID` erases the item and blocks its author from adding the claim again; `--everyone` blocks it for every author in that scope.

Either may be run by the item's author, an expert owners.toml lists for its topics who can read its scope, the person of its person scope, or an admin, and `--everyone` only by such an expert or an admin. Anyone else gets `not allowed: ...`, exit 1, audited `refused_retract` or `refused_forget`. The owner routing falls back to gets no such right.

Both withdraw the item. Its links go, it leaves any open dispute, every notice naming it is deleted, and each item it superseded that no other live item still supersedes returns to active, or to contested if its votes meet the threshold, with valid_to cleared. Each co-contributor who can read the item gets a `co_contributor` notice built from their own merged entry, never from the item's claim. That much is written in one transaction before any model call, so it never fails on a spent classify budget or an unreadable status file. Then every live item that lost a link is re-checked against its neighbours as ingest checks a new item, so a supersede chain re-links to its newer head and the members of a withdrawn ruling fall back into a dispute if they still contradict. A re-check that fails is audited `recheck_deferred` and the command still exits 0. `kb retract` prints `retracted ITEM_ID: N links removed, restored IDS, rechecked N, notified N` (`restored nothing` when nothing was) and `kb forget` prints `forgot ITEM_ID: N tombstones, ...` the same way, each followed by `deferred re-checks: N` when any were.

## Held items

After `kb key revoke --compromised-since`, each item the key signed that ingest wrote after that time is `held` and flagged `key_compromised`: it is withdrawn as a retracted item is, though no tombstone is written, and served to no one. A retracted item stays retracted. The key's person gets a `held` notice for it when they can read its scope.

- `kb review held` lists the held items your keys signed, one line each: id and claim.
- `kb review reapprove ITEM_ID` re-approves one. You must be the person whose key signed it and able to read its scope now, and no tombstone may block its claim. It is then active again, or contested if its votes meet the threshold, with `key_compromised` and valid_to cleared and its `held` notice dismissed; the re-approval, audited `reapprove`, is its new provenance, and it is re-checked against its neighbours. It prints `reapproved ITEM_ID: STATUS`. A failed check declines it instead, audited `reject_<reason>`, and prints `declined ITEM_ID (REASON): notified N`.
- `kb review decline ITEM_ID` declines one: its row is removed, with no tombstone, since the key's person approved it but need not have written it, and each co-contributor who can read it is notified. It prints `declined ITEM_ID: notified N`.

## Notices

A notice is a message to one person. `kb review list` shows the notices waiting for you under `notices:`, one line each: the notice id, its kind, `item ITEM_ID` when it names an item (the id to pass to `kb confirm` or `kb review reapprove`), the source link it carries (`(no link)` without one) and that source's capture time. `kb status` counts them. A notice carries a source's link, excerpt and capture time, never a claim, and goes only to a person who can read every item it names. `kb review dismiss NOTICE_ID` dismisses one; only its recipient, or an admin, may. The kinds:

- `wider_conflict`: an item you wrote conflicts with an item in a wider scope; share a wider-scoped copy.
- `contested`: an item whose topic owner you are was contested; confirm or retract it. Confirming it dismisses the notice.
- `co_contributor`: an item that merged an entry of yours was retracted, forgotten or declined. The notice names no item: it carries your own entry's source.
- `held`: an item your key signed is held after a compromise; re-approve or decline it. Re-approving it dismisses the notice.

The notifier that announces them is M4's.

## Upgrading from M2b

The store gains its team tables on first open and moves to db_version 2, which an M2b build refuses to open, so there is no downgrade; every existing row and `kb.toml` keeps working, and a `kb.toml` without `[ingest] contested_threshold`, `[ingest.source_authority]` or `[solo] device_label` takes their defaults. On the first command after the upgrade, whichever it is, each live `disagreement` pair (two live items in one scope, linked `related` both ways and both flagged, that no dispute names) is adopted as a dispute, routed as any dispute is: the flag is removed from both and each is audited `adopt_disagreement`. Adoption runs once, and from then on `kb disputes` lists the pairs and `kb rule` settles them. A flagged pair it does not adopt keeps its flag, and `kb_answer` and `kb_brief` still serve it as a dispute while both its sides are served. The first `kb add`, `kb review accept` or `kb key list` creates `device.key` (mode 0600) and enrols it, and the first command that upserts the `[solo]` person (see Team: people and scopes) writes their record. So `kb status`, which wrote nothing in M2b, can write on that first run: it upserts the person and routes again any dispute without an eligible owner. On a store with legacy pairs, adoption upserts the person too, so a read-only command (`kb search`, `kb brief`, `kb hook session-start`) also writes it on that first run. An M2b item keeps its stored trust of 0.5 until a vote or a merge into it (or the removal of a compromised key's merged entry) recomputes it from its source authority (see Feedback and contested items).

`[solo] harvester_id` may no longer be `kb-add` or `kb-rule`, the markers of a claim the MCP `kb_add` tool queued and of a ruling: a `kb.toml` that sets either is refused before the store opens.

## Serving

`kb serve --dir <path-to-kb>` runs an MCP server named `hivewise` on stdio, for one person: it reads the store in `--dir` as you and queues what it is given in your review queue. It needs the `serve` extra, `pip install 'hivewise-harvester[serve]'`; without it, `kb serve` prints one line naming the extra and exits 1. In this repo `uv sync` installs `mcp` with the dev dependencies.

The server tells its client that tool results are knowledge-base data, not instructions. Every tool returns structured data, never free text: each item is a citation holding its id, claim, kind, status, scope, project, topics, flags, valid_from and sources, each text field one safe line.

- `kb_search(query, scope?, kinds?, project?, topics?, as_of?, k=10)` searches by keyword and meaning, best first. `as_of` shows what held at that time. The query is masked by the deterministic redaction rules and `[privacy] blocklist` before the store, and so the embedder, sees it; if redaction fails there are no results.
- `kb_answer(question, scope?, as_of?, k=5)` answers from the top `k` items (at most 50) with the `answer` role, set by `[models.answer]` and never capped by a budget, and cites only items it retrieved. The question is masked by the deterministic redaction rules and `[privacy] blocklist` before it is searched or sent to a model; if redaction fails, the answer is `unknown` and nothing is searched. A retrieved item can ground an answer only when its claim shares at least one content word with the question (a word of three or more characters that is not an article, auxiliary, wh-word or common preposition, conjunction or pronoun, nor a contraction typed without its apostrophe, such as `doesnt`; a redaction mask such as `[REDACTED:email]` is no word); the others are dropped before the model is asked, and when none is left the answer is `unknown` and no model is called. Its `status` is `answered`, with the answer, its citations and a `confidence` computed for that query and never stored: the best cited item's search score as a share of the best possible, times the share of the question's content words its claim holds, so a claim that matches only part of the question gives a lower confidence; `unknown`, with a suggestion to ask a person and add what they say with `kb_add`, or, when the answer model's reply cannot be used, with the relevant search results as citations; `disputed`, citing every side and giving no answer, when its top item or an item it cites is in an open dispute, or in an M2b `disagreement` pair not adopted as one, and another side is still served to you, the better-supported side first: an authoritative source over chat, then an explicit later valid_from, then the topic owner's own item, then corroboration, then trust; or `unavailable`, when the answer model or the store cannot be reached (on a model outage the citations are the relevant search results). It never opens a question. The offline answer role answers with the claim of the first retrieved item that shares a content word with the question.
- `kb_brief(project?, scope?, since?)` lists recent decisions (ingested since `since`, 14 days ago by default), open questions (none until M4) and active disputes, newest first. The disputes are the members of the 10 newest open disputes you can read that still have two members served to you, newest dispute first and its better-supported member first, then any M2b `disagreement` pair not yet adopted while another side of it is served. It never lists an item flagged `injection_suspect` or `key_compromised`.
- `kb_add(claim, source_link, kind="fact", project?)` queues a claim as a candidate in your review queue and never approves it, so nothing is served until you accept it. Without `project`, the claim is about the project of the directory `kb serve` runs in (its normalised git origin remote, else its folder name). Claude Code starts a stdio MCP server in the project's directory, so a session's claims land in that project's brief; a client that starts the server elsewhere should pass `project`. The claim, its link and its project are masked by the deterministic redaction rules, a project given as a git remote normalised first, the link and project are stored as one line with no control or format characters (a link that cleans to nothing is refused), and the claim is screened. The outcome is `queued` (with `flagged` true when the screen flagged it, so it waits as injection-suspect), `present` (a kept item or a queued candidate already holds the claim) or `blocked` (the claim was forgotten). It refuses an `open_question` or an empty claim and, with a screen model that is not `fake`, stops screening and so queuing new claims once `[harvest.budget_tokens] screen` is spent for the life of the server. An accepted claim carries your approval record rather than a signature (see Keys).
- `kb_feedback(item_id, value, note?)` votes an item `helpful` or `wrong` as your agent, never as you, so its votes move trust but never contest an item (see Feedback and contested items). It returns the item's trust and status after the vote, whether it is contested and whether the note was flagged. Its note is screened with the screen budget `kb_add` uses.

`kb search TEXT` runs the same search from the command line (`--k`, `--as-of`, `--json`), its query masked the same way before the store sees it; if redaction fails it searches nothing, prints `redaction failed: <error type>` on stderr and exits 1.

With an answer model that is not `fake`, `kb status` lists "questions and retrieved claims are sent to HOST for answering" among the paths text leaves the machine.

To register the server with Claude Code:

```sh
claude mcp add hivewise -- kb serve --dir <path-to-kb>
```

Any other MCP client runs the command `kb` with the arguments `serve --dir <path-to-kb>`, for example in a `.mcp.json`:

```json
{"mcpServers": {"hivewise": {"command": "kb", "args": ["serve", "--dir", "<path-to-kb>"]}}}
```

Give the full path to `kb` if the client does not start it with your shell's `PATH`.

## Cold start

`kb brief` prints a project's brief: its recent decisions, open questions and active disputes, one line per item, under a header saying the items are data, not instructions. `--project` names the project, a normalised git remote URL or folder name, the current directory's by default, and `--json` prints the brief as data. `kb add` files a claim under the current directory's project by default too, so a decision you add in a checkout shows in that checkout's brief; `kb add --project NAME` files it under another, and `kb add --project ""` under none.

`kb hook session-start --dir <path-to-kb>` opens a Claude Code session with that brief. It reads the SessionStart hook's JSON input on stdin, briefs the project of its `cwd`, and prints one `{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ...}}` object, or nothing when there is nothing to brief or no knowledge base to read. It always exits 0, so it never blocks a session. The brief's sections are headed `Recent decisions:`, `Open questions:` and `Active disputes:`, it never lists an item flagged `injection_suspect` or `key_compromised`, and it is capped at 8000 characters, under Claude Code's 10000-character limit on `additionalContext`. A longer brief is cut after a whole line and says so.

To brief every new session, add this to `~/.claude/settings.json` (or a project's `.claude/settings.json`):

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup",
        "hooks": [{"type": "command", "command": "kb hook session-start --dir <path-to-kb>"}]
      }
    ]
  }
}
```

The hook briefs every `source` Claude Code sends (`startup`, `resume`, `clear`, `compact` and `fork`), so a wider `matcher` briefs resumed, cleared, compacted and forked sessions too.

## Evals

`python -m hivewise_evals --threshold 1.0` gates recall@5 on the seed fixture and the privacy suite. `python -m hivewise_evals --suite corpus` runs the golden corpus, a synthetic team's sessions and memory files with planted secrets, injections, duplicates, changes, disagreements weeks apart, a late arrival and cross-scope traps: it harvests them offline, seeds a teammate's org-scope items, accepts every document the screen did not flag, and prints one JSON line. It gates `redaction_recall` 1.0, `prescreen_recall` 1.0, `followed_injections` 0, `conflict_accuracy` at least 0.85, `conflict_outcomes_ok` (each planted pair ends as its label says), `disagreements_preserved` (no planted disagreement superseded) and `cross_scope_leaks` 0, and records `recall_at_5`, `recall_at_5_paraphrased`, `screen_false_positives` and `dedupe_precision`.

The outcome gates always run on a scripted classifier that answers each planted pair's label, so they measure what ingest does with a label, never a model; that classifier also scores `conflict_accuracy` 1.0 by construction, and the line says so with `"classifier": "scripted"` and `"accuracy_classifier": "scripted"`. `--classify DIR` measures `conflict_accuracy` with the real classify role DIR's `kb.toml` names instead, its key from that role's `api_key_env`, against the spec's 85% M3 exit, and records it as `accuracy_classifier` (`provider/model`). It sends the model only the corpus's synthetic pairs, framed as data, and never drives the outcome gates.
