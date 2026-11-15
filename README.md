# Hivewise

Self-hosted team knowledge base harvested from AI sessions, meetings, chat and agent memory, served to any LLM or agent over MCP and HTTP.

Status: M3b-2 Remote team, complete when CI is green: every team `kb` command runs against `kb server` over HTTP for a member without database access, signed in through `kb login` (see Remote commands on a member machine), with server-side expiry of the `kb_add` queue (see The server's kb_add queue), member-local tombstone sync (see Tombstone sync), per-deployment Postgres app roles (see Sharing a Postgres cluster) and the Docker Compose team tier (see Team tier with Docker Compose). It builds on M3b-1's team substrate: the Postgres store with row-level security, `kb server` with OIDC sign-in, agent tokens, bots and on-behalf-of grants, the five tools over MCP and HTTP, device key enrolment and the signed member push (see Team server, Postgres and Team mode on a member machine). M3a's team semantics run unchanged on it. The 85% conflict-accuracy exit is measured with a real classify model outside CI (see Evals), and each milestone records it in its deferral record: M3b-2's is [docs/superpowers/followups/2026-11-15-m3b2-deferred.md](docs/superpowers/followups/2026-11-15-m3b2-deferred.md).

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

## Model providers

Each completion role (`[models.extract]`, `[models.redact]`, `[models.screen]`, `[models.classify]` and `[models.answer]`) sets its own `provider`: `"fake"`, the offline rules, the default; `"openai"`, any OpenAI-compatible server, such as Ollama or vLLM, at `base_url`; or `"anthropic"`, Claude through Anthropic's Messages API. An `"anthropic"` role talks to `https://api.anthropic.com`, so switching the `provider` line `kb init` wrote is enough: its `base_url`, the local default `http://localhost:11434/v1`, counts as unset for Anthropic, and never receives the key. Any other `base_url`, such as a gateway, is used as given. For example, a Claude classify role:

```toml
[models.classify]
provider = "anthropic"
model = "claude-opus-5-5"
api_key_env = "HIVEWISE_MODEL_API_KEY"
max_output_tokens = 16000
```

`max_output_tokens` is higher than the 2048 default because Claude thinks adaptively before it answers, and that thinking counts toward the limit: an answer cut off at the limit is an invalid answer, charged to the role's budget and treated as a bad one. The key is read only from the environment variable `api_key_env` names, and is sent only in the `x-api-key` header; never write it in `kb.toml`. Each request asks for a structured output against the role's JSON Schema, with the bounds Anthropic does not accept (numeric ranges, string lengths, item counts) left out; the role still checks its answer against the full schema. Anthropic has no embeddings endpoint, so `[models.embed]` still needs `"fake"` or an `"openai"`-compatible server, and `provider = "anthropic"` there is a config error.

To measure conflict accuracy with Claude (see Evals), put a `kb.toml` holding that `[models.classify]` section in a directory outside the repo, export the key, and run `python -m hivewise_evals --suite corpus --classify DIR`. Each classify call is charged to `[harvest.budget_tokens] classify` in that `kb.toml`, thinking included, so raise it if the run stops on a spent budget.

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

Every command runs as the `[solo]` person (`[solo] person_id`, `solo` by default), whom the store keeps as a person record: a display name, the teams they belong to, their org and whether they are an admin. `kb add`, `kb review accept`, `kb key list`, `kb key revoke`, `kb disputes`, `kb rule`, `kb feedback`, `kb confirm`, `kb retract`, `kb forget`, `kb status`, `kb review reapprove`, `kb review decline`, `kb review dismiss` and the first MCP `kb_feedback` call upsert that record from `[solo]`: it is first written as an admin and a member of the `[solo] scope`'s team or org, and later rewritten only to take `[solo] display_name` or a team or org of the `[solo] scope` it lacks. In solo mode the single person is the admin. The CLI writes no other person; team members arrive by signing in to `kb server` (see Team server), and on the team store the `[solo]` person is one of them (see Postgres). Every rule below is nonetheless the team rule, checked in core against the stored person records, never only in the CLI.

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
- `kb key revoke KEY_ID` revokes a key of yours (an admin may revoke anyone's), and ingest refuses what it signs from then on; anyone else gets `not allowed: not the key's person or an admin`, audited `refused_revoke`. `--reason TEXT` is stored as the deterministic redaction rules and `[privacy] blocklist` leave it, as one line. `--compromised-since TIME`, a time with a UTC offset such as `2026-10-27T09:00:00+00:00` (any other time exits 2 before anything is written), also holds every item the key signed that was ingested after that time (see Held items) and removes every entry it merged into another item since then, recomputing that item's trust. Ingest time decides, never the signed approval time, which could be backdated. The earliest time ever given for a key is the one that counts, and a rerun completes the holds an earlier run left undone. It prints `revoked KEY_ID; held N items, removed M merged entries`. On a member machine in remote mode it revokes the key on the server through your signed-in session (`kb login` first; see Remote commands on a member machine).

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

In remote mode each of these runs on the team server, as you (see Remote commands on a member machine).

## Held items an admin settles

A held item can wait for no one: its key is gone, or the key's person can no longer read its scope (they left the team, say), so their re-approval would fail its read check. An admin who reads such an item settles it. `kb review held` lists those items to an admin, after the admin's own, under `held whose key's person cannot read them:`, one line each: id and claim. `kb status` names them to an admin as `held without a reader to re-approve: IDS` (`held_orphaned` under `--json`), and so does the server block of a remote `kb status`. The admin may `kb review decline ITEM_ID` one, which removes it with no tombstone and notifies each co-contributor who can read it, as the key's person's decline does; only the key's person may re-approve it. Anyone else, an admin who cannot read the item included, is refused, audited `refused_decline`, and over the server the refusal is answered exactly as an absent id, `not found`.

## Notices

A notice is a message to one person. `kb review list` shows the notices waiting for you under `notices:`, one line each: the notice id, its kind, `item ITEM_ID` when it names an item (the id to pass to `kb confirm` or `kb review reapprove`), the source link it carries (`(no link)` without one) and that source's capture time. `kb status` counts them. A notice carries a source's link, excerpt and capture time, never a claim, and goes only to a person who can read every item it names. `kb review dismiss NOTICE_ID` dismisses one; only its recipient, or an admin, may. The kinds:

- `wider_conflict`: an item you wrote conflicts with an item in a wider scope; share a wider-scoped copy.
- `contested`: an item whose topic owner you are was contested; confirm or retract it. Confirming it dismisses the notice.
- `co_contributor`: an item that merged an entry of yours was retracted, forgotten or declined. The notice names no item: it carries your own entry's source.
- `held`: an item your key signed is held after a compromise; re-approve or decline it. Re-approving it dismisses the notice.

The notifier that announces them is M4's.

## Upgrading from M2b

The first open by an M3b build gives the store its team tables and its tokens table and moves it to db_version 3 (`0003_tokens.sql`), which an M2b or M3a build then refuses to open, so there is no downgrade; every existing row and `kb.toml` keeps working, and a `kb.toml` without `[ingest] contested_threshold`, `[ingest.source_authority]` or `[solo] device_label` takes their defaults. On the first command after the upgrade, whichever it is, each live `disagreement` pair (two live items in one scope, linked `related` both ways and both flagged, that no dispute names) is adopted as a dispute, routed as any dispute is: the flag is removed from both and each is audited `adopt_disagreement`. Adoption runs once, and from then on `kb disputes` lists the pairs and `kb rule` settles them. A flagged pair it does not adopt keeps its flag, and `kb_answer` and `kb_brief` still serve it as a dispute while both its sides are served. The first `kb add`, `kb review accept` or `kb key list` creates `device.key` (mode 0600) and enrols it, and the first command that upserts the `[solo]` person (see Team: people and scopes) writes their record. So `kb status`, which wrote nothing in M2b, can write on that first run: it upserts the person and routes again any dispute without an eligible owner. On a store with legacy pairs, adoption upserts the person too, so a read-only command (`kb search`, `kb brief`, `kb hook session-start`) also writes it on that first run. An M2b item keeps its stored trust of 0.5 until a vote or a merge into it (or the removal of a compromised key's merged entry) recomputes it from its source authority (see Feedback and contested items).

`[solo] harvester_id` may no longer be `kb-add` or `kb-rule`, the markers of a claim the MCP `kb_add` tool queued and of a ruling: a `kb.toml` that sets either is refused before the store opens.

## Upgrading from M3a

The first open of an M3a store (db_version 2) by an M3b build adds its tokens table (`0003_tokens.sql`) and moves it to db_version 3, which an M3a build then refuses to open, so there is no downgrade. Every existing row and `kb.toml` keeps working: a `kb.toml` without `[store] adapter` stays on SQLite, and one without `[team] server_url` stays in solo mode, so nothing is pushed. A vote on a queued candidate, your own included, is now refused as `not found` and audited `refused_feedback`, as a vote on an item you cannot read is: a review queue is private.

## Serving

`kb serve --dir <path-to-kb>` runs an MCP server named `hivewise` on stdio, for one person: it reads the store in `--dir` as you and queues what it is given in your review queue. It needs the `serve` extra, `pip install 'hivewise-harvester[serve]'`; without it, `kb serve` prints one line naming the extra and exits 1. In this repo `uv sync` installs `mcp` with the dev dependencies.

`kb serve` stays the solo stdio server. On the team store (`[store] adapter = "postgres"`) it refuses to start, since every agent there is a principal `kb server` authenticates at its `/mcp` (see Team server). In team mode (`[team] server_url` set) its `kb_add` tool refuses with `kb_add is server-side in team mode; use <server_url>/mcp` and queues nothing: a push refuses a `kb_add` claim, so one queued locally could never reach the team.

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

## Team server

`kb server --dir <path>` runs the team server: browser sign-in, the HTTP API and MCP at `/mcp`, in one process over the team store. It needs the `server` extra, `uv pip install 'hivewise-harvester[server]'` (in this repo `uv sync` installs it), and `[store] adapter = "postgres"` (see Postgres): SQLite serves a single user, and only Postgres enforces the scope filter a second time, so `kb server` refuses a SQLite `kb.toml`. `--host` and `--port` override `[server] host` and `port`. Its access log is off, since it would print paths with their query strings; the audit log is the record. `/healthz` answers without authentication: it reads the store once and answers 200 `{"ok": true}`, or 503 `{"error": "unavailable"}` when the store cannot be read, so a supervisor sees a store the server cannot reach.

Its `kb.toml` has two more tables, written by hand. `public_url`, `issuer` and `client_id` are required; the rest show their defaults:

```toml
[server]
public_url = "https://kb.example.com"  # where people and agents reach the server
host = "127.0.0.1"
port = 8787
session_secret_env = "HIVEWISE_SESSION_SECRET"
session_hours = 12  # how long a browser session lasts
obo_minutes = 60  # how long an on-behalf-of grant lasts
admin_emails = []  # verified emails that make an admin at sign-in

[oidc]
issuer = "https://accounts.example.com"
client_id = "hivewise"
client_secret_env = "HIVEWISE_OIDC_CLIENT_SECRET"
scopes = ["openid", "email", "profile"]
algorithms = ["RS256", "ES256"]
# audience = "..."  # the audience of access tokens presented as bearers; the client id when unset
```

Secrets live only in the environment variables these tables and `[store]` name, never in `kb.toml`: `HIVEWISE_SESSION_SECRET`, required, which must hold at least 32 bytes because every session and grant is an HMAC-SHA256 under it (generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`); `HIVEWISE_OIDC_CLIENT_SECRET`, when the issuer gives the client a secret; and the DSN's (see Postgres). An empty variable counts as unset, and an error names the variable, never its value. The server reads `owners.toml` beside its `kb.toml` at start-up, where a malformed one is a config error naming its path and error type and `kb server` exits 1. While it runs it reloads the file when it changes, and then routes again every open dispute without an eligible owner; a reload that finds it malformed keeps the last good file and logs the error type.

**Running it.** Run `kb server` behind a TLS-terminating reverse proxy that rate-limits by client, at least on `/v1/push`, on `/auth/*` and on failed bearers (401 answers), and bind it to the proxy's side only (`[server] host` stays `127.0.0.1` by default). The server serves requests one at a time on one event loop, so one expensive request holds every member's:

- Model and embedder calls run on that loop: with a real `answer` or `embed` model, every request waits out each answer's or embedding's latency.
- `/auth/callback` calls the issuer's token endpoint synchronously, for up to 3 seconds, for anyone holding the cookie `/auth/login` sets.
- Every refused bearer and every refused push writes an audit row, on Postgres under the writer lock with a commit, so a flood of bad bearers grows the audit table and waits on every write.
- A body over 4 MiB is refused before it is read (413), and one holding more than 200,000 JSON values, or a push of more than 1,000 items, is a bad body (400) before anything checks a key; a member's batches hold at most 200 items.

The server has one screen budget for its whole life (`[harvest.budget_tokens] screen`), shared by every member: when a real screen model spends it, every `kb_add` and every feedback note answers 503 until `kb server` is restarted. The `[oidc] issuer`, and the server URL every member gives `kb enrol`, must be https: over http a network attacker can substitute the issuer's keys and forge any person, admins included, and a member's pushed claims travel in plaintext. Anyone the issuer authenticates gets a person at their first sign-in, with no allowlist: use an issuer, or a tenant of one, limited to the team. Supervise the process. A lost Postgres connection (a restart, a failover, an idle connection a load balancer drops) fails the request that meets it with 409 `{"error": "StoreError"}`, or 401 for a bearer request, whose verification is the first read of the store, and `/healthz` with 503; nothing is retried, so a write that failed is the caller's to resend, and the next request opens a new connection.

Every request runs as exactly one caller: a person (an OIDC bearer token verified against the issuer's JWKS, or the signed-in browser session), an agent token bound to one person, or a bot bound to team and org scopes. A request carrying an `Authorization` header is judged by that header alone: a bearer that fails is 401, and the session cookie is never consulted.

**Sign-in.** `/auth/login` sends the browser to the issuer (the authorization-code flow with PKCE), and `/auth/callback` signs the person in and lands on `/me`, or on the local path the sign-in started from, such as an enrol link. A subject's first sign-in creates its person: a fresh person id, the display name from the first of the `name`, `preferred_username`, `email` and `sub` claims that is non-empty as one safe line of at most 80 characters (suffixed when another person holds it: see Display names at sign-in), and admin when the issuer says the email is verified and `[server] admin_emails` lists it, matched exactly, case included. A later sign-in changes nothing, except that a verified email newly listed makes an admin of a person never demoted: a person an admin demoted over `PATCH /v1/persons/{id}` stays demoted while the email stays listed, and an admin re-promotes them with `PATCH` `{"admin": true}`. Teams, org, display name and other identities change only through the persons API. The session is a sealed cookie (`hw_session`: HttpOnly, SameSite=Lax, and Secure on an https `public_url`) of which the server keeps no record, so `POST /auth/logout` clears the browser's cookie, but a copied cookie stays valid until `[server] session_hours` runs out. A cookie never authorises a write from another origin: a request it authenticates whose method is not GET or HEAD must carry `Origin` equal to `public_url`, else 403 `{"error": "csrf"}` and nothing is written. `GET /me` says who the caller is and which scopes they read; a person also sees whether they are an admin and the `kb enrol` line that enrols a member's device for them, an agent sees its person without their admin rights, and a bot sees its token record.

**Tokens and bots.** A person signing in as themself (an OIDC bearer or the session), not through an agent or a grant, mints an agent token for themself with `POST /v1/tokens` `{"label": "...", "kind": "person"}`. The token, `hwt_<token id>_<secret>`, is shown once, in that response; the store keeps only its secret's SHA-256. An agent reads as its person, never with their admin rights, and its token does not expire: it is revoked. An admin mints a bot with `{"label": "...", "kind": "bot", "scopes": [...], "owner": PERSON_ID}`, bound to team and org scopes and owned by a person who reads every one of them. A bot reads only its bound scopes, never a person scope, and its `kb_add` lands in its owner's review queue under its label. A bot whose owner can no longer read one of its scopes is suspended (403 `{"error": "token_suspended"}`) until an admin names a new owner with `PATCH /v1/tokens/{token_id}` `{"owner": PERSON_ID}`. `GET /v1/tokens` lists your tokens (an admin names anyone's with `?person_id=`), and `POST /v1/tokens/{token_id}/revoke` with `{}` revokes one, by its owner or an admin.

**On-behalf-of grants.** A person signing in as themself (an OIDC bearer or the session) lets one agent or bot token act for them with `POST /v1/obo` `{"token_id": TOKEN_ID}`. The answer is a grant, shown once, stored nowhere and lasting `[server] obo_minutes`. The agent sends it in `X-Hivewise-On-Behalf-Of` beside its own bearer and then reads as that person, and a bot reads the bound scopes that person reads, never a person scope; it never holds the person's own OIDC token. Each such request is audited `on_behalf_of`, and every audit row it writes names the person. A grant is never a bearer. A header that is not an unexpired grant to the presenting token (a raw OIDC token among them) is 401 `{"error": "on_behalf_of_rejected"}`, and the header beside a person's own bearer is 400. Every id of the token shape gets a grant, live or not, so the exchange tells no one whether a token exists.

**Enrolment.** `GET /enrol?key=&label=&person_id=` is the page a member's `kb enrol` link opens (see Team mode on a member machine). Signed in as the person the link names, they see the device label and the first 12 characters of the key id, type the last 4 their terminal printed, and confirm; the server enrols the public key for them. Nothing secret travels, and the page runs no script. `GET /v1/keys/{key_id}/status?person_id=PERSON_ID` answers `{"enrolled": ..., "revoked": ...}` for that key and person, without a sign-in. A key id's enrolment status is public by design: key ids are hashes of public keys and name no person. That route reveals it to anyone who names the key and its person, and the push's 401 codes reveal `revoked_key` and `stale_push` to the key's holder; a batch the key's signature does not cover is answered `unknown_key`, as for a key never enrolled. `GET /v1/keys` lists your keys (an admin names anyone's with `?person_id=`), and `POST /v1/keys/{key_id}/revoke` `{"compromised_since": ..., "reason": ...}` (both optional; `{}` revokes with neither) revokes one as `kb key revoke` does (see Keys and Held items): by the key's person or an admin, signed in as themself and not through an agent or a grant. Its answer names only the items the caller reads (what was held, unmerged, re-checked or deferred, and the notices about those), every list counted over those alone, so a link from a scope the caller cannot read never tells that an item exists. A key's enrolment and revocation are audited on the key id.

**Push.** `POST /v1/push` takes a member's batch of approved items, signed as a whole by an enrolled device key, which is its only credential: no bearer and no session. A batch of more than 1,000 items is a bad body (400), refused before anything checks a key, alike whatever key it names. A batch is refused with 401 `unknown_key` when its key is unknown or its signature does not verify, `revoked_key` when its key is revoked, and `stale_push` when it was sent more than an hour from the server's clock; each refusal is audited `refused_push`. Each item is then bound to the key's person: its approver and author must be that person, and its author name not another person's display name or confirmed speaker name; it must carry no `kb-add` or `kb-rule` marker, no `ruling` source and no field the server manages. An item that fails is rejected with its reason, audited `reject_<reason>` and never ingested. Every other item goes through ingest, which verifies its own signature (see Keys). The answer holds one result per item; an id already held where the key's person cannot read is answered `noop`, naming nothing of what holds it.

**Review over HTTP.** A `kb_add` over the server queues its claim in the review queue of the person behind the caller: the person, an agent's person, a bot's owner. `GET /v1/review` lists that queue, `POST /v1/review/accept` `{"targets": [...], "include_flagged": false}` approves and writes, and `POST /v1/review/reject` `{"item_ids": [...]}` discards. Review is for a person signed in as themself: an agent, a bot and an on-behalf-of caller are refused 403 `{"error": "humans_only"}`. Only `kb_add` candidates in scopes the reviewer reads now are listed, accepted or rejected; an accepted one carries the reviewer's approval record and no signature.

**Persons.** `GET /v1/persons` lists the persons who share a scope with you (an admin sees everyone), and `GET /v1/persons/{person_id}` shows one, with their linked identities only to themself or an admin. `PATCH /v1/persons/{person_id}` sets `display_name`, `teams`, `org` and `admin`, which are an admin's to set, and `slack_user_id` and `git_email`, which the person sets too. Each text is stored as one safe line. A display name is cut to 80 characters, while an identifier (a team, the org, a Slack id, a git email) longer than 80 is refused, never cut, since two cut team ids could become one scope. A team belongs to one org, and the last admin cannot step down. A change of teams or org routes every open dispute again. `POST /v1/persons/{person_id}/speaker-names` `{"name": "..."}` links a speaker name, by the person or an admin (a name another person holds, only by an admin), and `DELETE` with the same body unlinks it; a name over 80 characters is refused, and a person holds at most 32. A speaker name is never linked by matching a name. A bot reads and administers no person.

**The HTTP routes and `/mcp`.** `POST /v1/search`, `/v1/answer`, `/v1/brief`, `/v1/add` and `/v1/feedback` are the five tools (see Serving) as the caller, each answering inside a `{"data": ...}` envelope; a vote over HTTP is the caller's own. Every `/v1/*` POST and PATCH needs `Content-Type: application/json` (else 415 `{"error": "content_type"}`), and a body over 4 MiB (413), nested deeper than 32 or holding more than 200,000 JSON values (400) is refused. A tool that fails unexpectedly answers `InternalError`, and the server logs only the failure's type. An id the caller cannot read is answered exactly as an absent one: 404 `{"error": "not found"}`, and over MCP the tool error `Error executing tool <tool>: not found`. `/mcp` serves the same five tools over MCP's streamable HTTP transport, stateless and answering JSON, to an agent or bot token or a person's OIDC token, and accepts as its `Host` only the public URL's host and the address `kb server` binds. It advertises no OAuth flow, so an MCP client is never led to sign a person in and hold their own token: give each agent a token from `POST /v1/tokens`. A `kb_feedback` vote over MCP is an agent's vote whatever the bearer, so it moves trust and never contests an item. To register the server with Claude Code:

```sh
claude mcp add --transport http hivewise https://kb.example.com/mcp --header "Authorization: Bearer hwt_..."
```

## Display names at sign-in

A person's first sign-in takes the display name from the issuer's claims (see Sign-in), unless another stored person already holds it as a display name or a confirmed speaker name, compared as claims are, ignoring case, spacing and trailing punctuation. Then the new person's name gets a suffix: the name, cut to fit, then a space and the last six characters of their person id in parentheses, such as `Sam Lee (4K7Q2Z)`, or the whole person id in parentheses when that is held too. The result is never longer than 80 characters. Name-keyed tombstones are keyed under the person id and the normalised display name, so one person's never blocks a namesake who signs in later. An admin's `PATCH /v1/persons/{person_id}` to a display name another person holds is refused 400.

Sign-in checked nothing before M3b-2, so two persons created earlier can share a name. An admin should find such namesakes in `GET /v1/persons` and rename all but one by hand, with `PATCH /v1/persons/{person_id}` `{"display_name": "..."}`.

## Postgres

`[store] adapter = "postgres"` keeps the store in Postgres with pgvector, on the DSN held by the environment variable `[store] dsn_env` names (`HIVEWISE_PG_DSN`); an empty variable counts as unset, and an error names the variable, never the DSN. The `kb` CLI needs the `postgres` extra for it (`uv pip install 'hivewise-harvester[postgres]'`), which the `server` extra brings.

The store runs as the role `[store] app_role` names (`hivewise_app` by default; lowercase letters, digits and underscores, at most 63 characters, never starting `pg_`). The DSN's user migrates the store on its first open, and on every open grants that role the schema. It needs `CREATEROLE` the first time, to create `hivewise_app`, which the first migration still creates and grants to it whatever `app_role` says, and the configured `app_role` when that is another; or else membership in each, granted by whoever created it; `CREATE` on the schema its tables go in; and `CREATE EXTENSION vector` once per database, or a superuser runs that once. After migrating, the store pins that user's resolved search path for the session and then switches to the configured `app_role` with `SET ROLE`, so a `"$user"` schema the tables went in stays on the path. The role owns nothing, and the store refuses it when it is a superuser or bypasses row security. When `app_role` is not `hivewise_app`, every open also takes `hivewise_app`'s privileges on the schema away.

A Postgres role belongs to the whole cluster, so a deployment that keeps the default `hivewise_app` shares it with every Hivewise database in its cluster: another deployment's database owner, who can `SET ROLE hivewise_app`, can read and write this store, every scope included. Run such a deployment on a Postgres cluster of its own (staging and production, or two teams, each on its own), and never give another deployment's owner that cluster. To share one cluster, give every deployment its own role and login instead (see Sharing a Postgres cluster).

Row-level security enforces the scope filter a second time, never instead of it. Every query keeps the scope filter it runs on SQLite, and every read for a reader also runs in a transaction whose `hivewise.scopes` setting is that reader's scopes, which the policies check: a row outside them is invisible even to a query that forgot its filter, and with the setting unset nothing is visible. Because the store runs as its configured `app_role`, this holds on a superuser DSN too. Writers on separate connections, such as two servers or `kb server` beside the operator's CLI, take one advisory lock per write, so they serialise as SQLite's writers do.

The operator, who has database access, runs every M3a `kb` command on the team store. On it the CLI runs as the `[solo]` person, who must be a stored person, read there and never written: sign in to `kb server` first, then set `[solo] person_id` to the person id `/me` shows (an empty one, or one not on the store, is refused). The CLI then reads only that person's scopes: their person scope, their teams and their org. Run every `kb` command on the team store with `--dir` set to the `kb server` directory, so it reads the server's `kb.toml` (with `[solo] person_id` set as above) and its one `owners.toml`: the listed-expert authority of `kb forget` and `kb retract`, and the reroutes `kb status`, `kb disputes` and `kb rule` run, then read the file the server routes by. `kb serve` refuses on the team store (see Serving).

A forgotten item's row is deleted with its index entries, but Postgres has no secure delete: its text can remain in dead tuples until `VACUUM` reclaims them, so run `VACUUM` after a `kb forget` whose text must leave the disk.

## Sharing a Postgres cluster

Several deployments (staging and production, or two teams) can share one Postgres cluster only when each has both of these of its own:

1. its own `[store] app_role`, the role its store runs as;
2. its own DSN login user: a distinct, non-superuser login that owns its own schema and is granted its own app role and no other deployment's.

Two deployments are isolated only with both. The same login across deployments is not isolated, whatever their `app_role`s say: the store grants its role to the DSN's user, so one login shared by two deployments owns both schemas and holds both roles, and can `SET ROLE` or `RESET ROLE` into the other's rows. No setting makes it so.

Every deployment on a shared cluster, the first included, must set a non-default `app_role`. The first migration (`0001_init.sql`) still creates `hivewise_app` and grants it to every migrating owner, so a deployment left on the default `hivewise_app` is readable by every other deployment's owner on the cluster through `SET ROLE hivewise_app`. A deployment that keeps the default needs a cluster of its own (see Postgres).

The operator's admin connection (a superuser) sets each deployment up once, before its first `kb server` or `kb` command: it creates the deployment's app role and grants it only to that deployment's login, since a non-superuser login without `CREATEROLE` cannot create it, and from PostgreSQL 16 only a superuser or a holder of `ADMIN OPTION` may grant it. The login also needs membership in `hivewise_app`, which the first migration requires; every open of a store with its own role takes `hivewise_app`'s privileges on that schema away. For example, with `[store] app_role = "kb_staging_app"` in staging's `kb.toml`, connected to the deployment's database (the one its DSN names), since an extension is installed per database:

```sql
CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;  -- once per database
CREATE ROLE hivewise_app NOLOGIN;  -- once per cluster, unless it exists
CREATE ROLE kb_staging_app NOLOGIN;
CREATE ROLE kb_staging LOGIN PASSWORD '<password>';
GRANT kb_staging_app TO kb_staging;
GRANT hivewise_app TO kb_staging;
CREATE SCHEMA kb_staging AUTHORIZATION kb_staging;
```

Staging's DSN then names the login `kb_staging`, whose default search path (`"$user"`) selects its schema. Production gets its own role, login and schema the same way, and no login is ever granted another deployment's app role.

## Team tier with Docker Compose

`deploy/compose` runs the team tier: `kb server`, built from this repository by `deploy/compose/Dockerfile`, over Postgres with pgvector. Every image is pinned by exact tag: `pgvector/pgvector:0.8.7-pg17` for Postgres, and for the server `python:3.12.16-slim-bookworm` with uv from `ghcr.io/astral-sh/uv:0.9.30`. The server image installs the `kb` CLI with the `server` extra and no dev dependencies, and runs `kb server --dir /config` as the unprivileged uid 10001.

1. Copy `deploy/compose/.env.example` to `deploy/compose/.env`, which git ignores, and replace each `change-me`: `POSTGRES_PASSWORD` (URL-safe characters only, since the server's DSN carries it), `HIVEWISE_SESSION_SECRET` (at least 32 bytes, such as the output of `openssl rand -base64 48`) and `HIVEWISE_OIDC_CLIENT_SECRET` (empty when your issuer gives the client none). Never commit `.env`.
2. Put a TLS-terminating reverse proxy in front of the server, and configure it before anything starts. The server listens on plain HTTP on port 8787, and `docker-compose.yml` publishes that port on `127.0.0.1` only (`"127.0.0.1:8787:8787"` under `ports`), so only a proxy on the same host reaches it. Have the proxy rate-limit as Running it (under Team server) says. Then edit `deploy/compose/kb.toml`, mounted read-only at `/config/kb.toml`:
   - set `[server] public_url` to the proxy's https URL, never `http://localhost:8787`: the `[oidc] issuer` and the server URL members give `kb enrol` must be https;
   - set `[oidc] issuer` and `client_id` to the client registered for the server, whose redirect URI is `<public_url>/auth/callback`;
   - set `[server] admin_emails`.

   It holds no secret: every secret comes from the environment that `docker-compose.yml` sets from `.env`. The repository tracks it (`.gitignore` negates `deploy/compose/**/kb.toml`), so keep your deployment's copy out of your commits.
3. From the repository root, run `docker compose -f deploy/compose/docker-compose.yml up -d --build --wait`.

Postgres counts as healthy once `pg_isready -h 127.0.0.1` answers over TCP, and the server waits for that, connecting once at start-up; the server counts as healthy once `/healthz` answers 200. The store lives in the `pgdata` volume, so `docker compose down` keeps it and `down -v` deletes it. Compose's Postgres serves this one deployment, on the default `app_role`, as a cluster of its own (see Postgres).

A proxy on another host needs the port published to that host's interface alone, never on every interface. To upgrade, change the pinned tags in the Dockerfile and `docker-compose.yml`, then run the `up` command again; the store migrates on its first open.

`deploy/compose/docker-compose.e2e.yml` and `deploy/compose/e2e/kb.toml` are the CI end-to-end run's override, with a fake OIDC issuer that signs anyone in: never deploy them (see CONTRIBUTING.md).

## Team mode on a member machine

`[team] server_url` in a member's `kb.toml` makes their install push what they approve to the team server, in this order:

1. Sign in to the server in a browser. `/me` shows the line to run: `kb enrol SERVER_URL --person-id <id> --display-name <name>`.
2. Run it. It rewrites `[solo]` to name that person (and a `[solo] scope` that was the old person's own person scope to the new one's), sets `[team] server_url` in place, which puts the install in team mode at once, whatever the server answers, and then prints a link to the server's enrol page naming this device's public key; only the public key is sent. Open the link signed in, check the key id it shows against the one printed, type its last 4 characters and confirm. `kb enrol` waits up to `--wait` seconds (300) for the server to report the key enrolled, then prints `enrolled KEY_ID` and records the enrolment beside `kb.toml`; with `--wait 0` it prints the link and exits, and a second run prints `enrolled KEY_ID`. A `[solo] person_id` that is no server person id is refused, and so is a change of person while candidates or batches wait for the old one.
3. `kb add` and `kb review accept` refuse, changing nothing, until `kb enrol` has reported `enrolled` for this device's key and the `[solo]` person. From then on they sign each approved candidate with the device key and queue it in `push-queue/` beside `kb.toml` (readable by its owner only), print `queued ID`, and push the queue; a failed push leaves it queued, and the command still exits 0.

`kb push` sends the queue, oldest batch first, each signed as a whole, and prints `pushed N batches: written N, merged N, noop N, rejected N, blocked N; N left` and a `rejected REASON: N` line per reason. A batch stays queued until the server has answered it, so it is never lost, and the server writes a resent one once, since ingest is idempotent by id. One accept queues at most 200 items a batch, a long document's many candidates in several. One the server refuses as invalid moves to `push-queue/refused`. A 401 stops the push with the batch still queued: `push failed: HTTP 401 revoked_key; run kb enrol`, and likewise for `unknown_key`, the codes after which the device key must be enrolled again. The server answers `unknown_key` too for an enrolled key whose batch signature does not verify, so on `unknown_key` the CLI asks the server for its own key's status, and when the key is enrolled and live prints `push failed: the server could not verify this batch's signature` instead, the batch still queued, since enrolling again would change nothing. An item the server rejects for a reason that can pass later (its signature is by a key revoked since it was queued, its approver does not read its scope yet, or its author name is another person's for now) comes back to the local review queue unapproved and unsigned, for you to approve again: nothing re-signs it, since a revoked key may have been compromised. An item the server rejects for any other reason is kept, as it was sent, in `push-queue/rejected` (readable by its owner only) under its batch's file name before the batch file goes, so nothing you approved disappears. `kb status` shows what the server rejected under `server rejections:`, by reason, then `push queue: N items in N batches`, `push refused: N batches in push-queue/refused`, `push rejected: N items kept in push-queue/rejected: ID ...` (`push_queue.rejected_ids` under `--json`) and `returned for re-review: N items the server rejected for now; run kb review`, each when it has something to show, and names the server among the paths text leaves the machine.

In remote mode `kb key revoke KEY [--compromised-since T] [--reason TEXT]` revokes the key on the server through your signed-in session (`kb login` first; see Remote commands on a member machine), as the key's person or an admin, and prints `revoked KEY; held N items, removed M merged entries`, counted over the items you read. Nothing is written locally. When the revoked key is this device's, it also prints `this device's key is revoked; run kb enrol`, and `kb enrol` afterwards retires it, enrols a fresh one and prints its link. An admin can also run `kb key revoke` on the team store (`[store] adapter = "postgres"`). There is no `kb key rotate`.

## Remote commands on a member machine

A member's install is in remote mode when its `kb.toml` sets `[team] server_url` and its store is not the team's Postgres (`[store] adapter` is not `postgres`). An operator on the team store is never in remote mode: every command runs on the team store there (see Postgres). In remote mode the team's commands run on `kb server` over HTTP, as you in person, never on this machine's copy of the team state.

To sign in:

1. Sign in to the server in a browser and run the `kb enrol` line `/me` shows (see Team mode on a member machine), so `[solo] person_id` names you.
2. Run `kb login`. It keeps a fresh secret verifier in `login.json` beside `kb.toml` (readable by you alone) and prints a link to the server's `/auth/cli` page.
3. Open the link in the browser you signed in with. The page shows your sign-in code, which the server accepts for 5 minutes and only with that verifier.
4. Within 10 minutes of `kb login`, run `kb login --code CODE`. It trades the code and the verifier for a session, keeps it in `session.json` beside `kb.toml` (mode 0600) and prints `signed in to HOST as PERSON_ID until TIME`. A code the server refuses prints `the code was not accepted; run kb login again` and exits 1. A session for anyone but the `[solo]` person is refused and not kept.

The session is never printed, and is sent only as the `hw_session` cookie, with the `Origin` the server named, to `[team] server_url`: a `session.json` saved for another server URL or another person sends no request. It lasts `[server] session_hours` (12), as a browser session does, and the server's clock decides: once it lapses, a remote command prints `your sign-in to HOST is no longer valid; run kb login`. `kb logout` deletes `session.json` only and sends nothing, since the server keeps no record of sessions. A stolen `session.json` therefore acts as you, admin rights included, until it expires: keep the `kb.toml` directory private to you.

The remote commands:

- `kb search` (its results carry no score), `kb brief` and `kb hook session-start`, which still always exits 0 and prints nothing on stdout when the server is down or slow, the session is gone or refused, or the answer is not a brief, each connect, write and read waiting at most 5 seconds. These read only the server: your pre-team items, which live only in this machine's store, are not searched or briefed in remote mode until pushed;
- `kb disputes`, `kb rule`, `kb feedback` and `kb confirm`;
- `kb retract` and `kb forget`, which still erase your pre-team items here: when the server answers not found for an id this machine's store holds, the command erases it locally exactly as it does without a server (the same lines and audit), and sends nothing more. An id held in neither place is `not found`;
- `kb key list` (which creates no key) and `kb key revoke` (see Team mode on a member machine);
- `kb review held`, `kb review reapprove`, `kb review decline` and `kb review dismiss`;
- the server's sections of `kb review list` and the server block of `kb status` (below);
- `kb review show --server TARGET`, `kb review accept --server TARGET... [--include-flagged]`, `kb review reject --server ID...` and `kb review requeue --server KEY`, which act on your `kb_add` queue on the server (see The server's kb_add queue). They need no device key: a `kb_add` candidate carries the reviewer's approval, never a signature. Outside remote mode `--server` exits 2 and sends nothing.

`kb add`, `kb review accept` without `--server` and `kb enrol` work as in team mode, and so do `kb push` and `kb harvest`, which also sync tombstones (see Tombstone sync). Every free-text argument is masked by the deterministic redaction rules and `[privacy] blocklist` on this machine before it is sent (a search query, a project, a feedback note, a ruling claim, a revocation reason), and the server masks it again with its own; if redaction fails, nothing is sent and the command exits 1. `kb status` lists "kb's remote commands send their arguments (search queries, projects, feedback notes, ruling claims, revocation reasons) to HOST" among the paths text leaves the machine.

A remote command that fails prints one line on stderr: `not signed in to HOST; run kb login` without a session, `your sign-in to HOST is no longer valid; run kb login`, `not found: ID`, `not allowed: CODE`, `server refused: CODE` (409), `server unavailable: CODE` (503), `server answered STATUS` or `server unreachable (ERROR TYPE)`, each exiting 1, or the server's reason for a bad request (400), exiting 2. An id you cannot read on the server is answered exactly as an absent one, `not found`.

`kb review list` in remote mode lists this machine's queue and expired documents, then the server's part, read whole before any of it prints: `server queue:` with a line per document in your `kb_add` queue there, `server expired documents: N (kb review requeue --server KEY)` with a line per document, then the server's flagged feedback notes and the notices waiting for you there. When any server request fails it prints nothing from the server, one line on stderr, and exits with that line's code. Without `session.json` it lists only this machine's sections and exits 0. `--json` lists this machine's documents alone.

`kb status` in remote mode adds `signed in: HOST as PERSON_ID until TIME`, or `signed in: no (run kb login)`, never the session itself. Signed in, the server block follows the local sections: `server: HOST`, the server's item counts by status, counted only over the scopes you read there and never over anyone's candidates or expired items, `server queue: N documents, N candidates (N flagged), N expired` for your `kb_add` queue there, then the server's team-state lines, worded as the local ones: disputes without an eligible owner, for an admin the contested items without a listed expert, flagged feedback notes, notices, held items your keys signed and, for an admin, the held items no key's person can settle (see Held items an admin settles). `--json` gives it as `server` (null signed out, `{"error": CODE}` when it failed) and the sign-in as `signed_in`. When the server part fails, the local sections still print, then one line on stderr, and `kb status` exits with that line's code: 1, or 2 for a 400. Without `session.json` it prints only the local sections and exits 0.

## The server's kb_add queue

A `kb_add` over the server queues a candidate in a person's review queue on the team store (see Review over HTTP). The server expires each unapproved `kb_add` candidate that has waited longer than `[harvest] review_expiry_days` (14) of its `kb.toml`, as `kb review list` expires a local one. It sweeps every person's queue at most once every 10 minutes of its clock, on the first request after that and before the request runs, audited with the actor `server`. A sweep that fails is logged by its error type and fails no request, and the next request sweeps again. It never expires an approved candidate waiting to be written, one requeued within the window, or a candidate the operator's CLI harvested onto the team store, which that CLI expires.

`GET /v1/review/expired` lists your own expired `kb_add` documents there, and `POST /v1/review/requeue` `{"target": ...}` brings one back into your queue, its window starting again; both are for a person signed in as themself. From a member machine, `kb review list` shows them under `server expired documents:`, `kb review show --server KEY` shows one, and `kb review requeue --server KEY` requeues one and prints `requeued N candidates`. Only your own expired `kb_add` candidates can be requeued: anyone else's is `not found`.

## Tombstone sync

A member's machine keeps copies of what it approved: its review queue's candidates and expired rows, and the batches in `push-queue/`, `push-queue/refused` and `push-queue/rejected`. When an item is forgotten or retracted on the team server, the machine removes its copies of it on the next sync. In remote mode and signed in, `kb push` syncs after its push, and `kb harvest` before it harvests (a `--dry-run` does not sync). The sync discards a local candidate, deletes a local expired row with no tombstone, and removes the item from every queued, refused or rejected batch file, removing a file left empty. It prints `removed N local copies of forgotten items` when any went, on stderr under `kb push --json`.

It asks `GET /v1/tombstones?since=TIME` from where the last sync ended, kept in `harvest-status.json` (every stone the server holds, the first time), and `kb status` shows `tombstone sync: until TIME`. The page names ids, never a keyed hash, since a member's machine never holds the per-KB secret. It names an id only to a person whose own audit rows record a copy of it they hold: their own written push, or their own forget or retraction of it, so no other scope's erasures show. It ends 5 minutes before the server's now, so a stone still committing is on the next page. The sync is best-effort: without `session.json` it is skipped silently; any other failure prints `tombstone sync skipped (CODE)` on stderr; neither changes the exit code.

## Still needing database access

Nothing. M3b-1 left `kb search`, `kb brief`, `kb hook session-start`, `kb disputes`, `kb rule`, `kb feedback`, `kb confirm`, `kb retract`, `kb forget`, `kb key list`, `kb key revoke`, `kb review held`, `reapprove`, `decline`, `dismiss`, the notices of `kb review list` and `kb status` working only where the team store is. M3b-2 serves each of them over HTTP against `[team] server_url`, with the same not-found rule (see Remote commands on a member machine).

## Evals

`python -m hivewise_evals --threshold 1.0` gates recall@5 on the seed fixture and the privacy suite. `python -m hivewise_evals --suite corpus` runs the golden corpus, a synthetic team's sessions and memory files with planted secrets, injections, duplicates, changes, disagreements weeks apart, a late arrival and cross-scope traps: it harvests them offline, seeds a teammate's org-scope items, accepts every document the screen did not flag, and prints one JSON line. It gates `redaction_recall` 1.0, `prescreen_recall` 1.0, `followed_injections` 0, `conflict_accuracy` at least 0.85, `conflict_outcomes_ok` (each planted pair ends as its label says), `disagreements_preserved` (no planted disagreement superseded) and `cross_scope_leaks` 0, and records `recall_at_5`, `recall_at_5_paraphrased`, `screen_false_positives` and `dedupe_precision`.

The outcome gates always run on a scripted classifier that answers each planted pair's label, so they measure what ingest does with a label, never a model; that classifier also scores `conflict_accuracy` 1.0 by construction, and the line says so with `"classifier": "scripted"` and `"accuracy_classifier": "scripted"`. `--classify DIR` measures `conflict_accuracy` with the real classify role DIR's `kb.toml` names instead, its key from that role's `api_key_env`, against the spec's 85% M3 exit, and records it as `accuracy_classifier` (`provider/model`). It sends the model only the corpus's synthetic pairs, framed as data, and never drives the outcome gates.
