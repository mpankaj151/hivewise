# Hivewise

Self-hosted team knowledge base harvested from AI sessions, meetings, chat and agent memory, served to any LLM or agent over MCP and HTTP.

Status: M2b Ingest and serving complete when CI is green. Next: M3 Team.

- Design: [docs/superpowers/specs/2026-10-10-hivewise-design.md](docs/superpowers/specs/2026-10-10-hivewise-design.md)
- Licence: Apache-2.0

This repo holds code only. Each team's knowledge lives in its own private store and never enters this repo.

## Harvesting

`kb harvest` reads your Claude Code, Codex, Copilot CLI and OpenCode sessions, those of the CLIs `[harvest.sessions] clis` lists (or session-browser's summaries of them, when session-browser is installed), and your agent memory files. It puts each one through the privacy pipeline (filter, deterministic redaction, injection screen, extraction, model redaction) and queues the claims it finds as candidates. Nothing reaches the knowledge base until you accept it.

A settled transcript whose file has not changed since a run last decided on it is not parsed again. A session with no typed prompt, such as one driven through the Agent SDK, is harvested from session-browser's summary when there is one, and is otherwise counted as ignored.

- `kb harvest` harvests every enabled source. `--source sessions` or `--source memory` (repeatable) harvests only those, `--limit N` sets the documents per batch, and `--dry-run` runs the pipeline and counts without writing anything.
- `kb review list` expires candidates left unreviewed longer than `review_expiry_days`, then lists the queue, one line per source document, and any expired documents.
- `kb review show TARGET` shows one document's candidates and their flags, and under each candidate its source excerpt, topics, project and valid_from. Each piece of item text, and each document's link in the header line `list` and `show` print, prints on one line: line breaks and control characters become spaces, and format characters are dropped. `--json` prints the text as stored. A target is a document key, a document link or an item id.
- `kb review accept TARGET...` approves and writes the candidates. Injection-suspect ones are skipped unless you pass `--include-flagged`.
- `kb review reject ID...` discards candidates.
- `kb review edit ID` rewrites a candidate's `--claim`, `--kind` or `--topic` before you accept it. A new claim is masked by the deterministic redaction rules and `[privacy] blocklist`, as harvested text is, and if redaction fails the edit is refused with exit 1.
- `kb review requeue TARGET` brings an expired document back into the queue.
- `kb status` shows per-source health, token spend, the queue and every path by which text leaves the machine.

A candidate can carry three flags:

- `injection_suspect`: its text looked like instructions to an AI. Accepting it needs `--include-flagged`.
- `low_confidence`: the extraction model was less sure than `[harvest] low_confidence`.
- `redaction_unverified`: the model redaction pass failed, ran out of budget or gave an answer that did not check out, so only the deterministic rules masked it.

A kept item can carry a fourth, `disagreement`: ingest found that it and another kept item contradict each other (see Ingest).

In `kb.toml`, `[models.extract]`, `[models.redact]` and `[models.screen]` choose the model for each role (keep `provider = "fake"` to stay offline). `[harvest]` sets chunk size, the confidence threshold and review expiry, and `[harvest.budget_tokens]` caps the tokens each role may spend in one run (extract and screen 200000 each, redact 50000). A document that starts within budget is finished, so a run can overspend by one document, and a `fake` role is never capped. `[harvest.sessions]` holds `clis`, the CLIs whose sessions are harvested (`"claude"`, `"codex"`, `"copilot"` and `"opencode"`; each is opt-in, and a name not in that list is a config error), where each CLI keeps its sessions (`copilot_state_dir` for Copilot CLI, and `opencode_db` for OpenCode's database, which is only ever opened read-only), where session-browser lives and how long a session must settle.

Upgrading from M2a: `kb init` now writes `clis = ["claude", "codex", "copilot", "opencode"]`, but a `kb.toml` without `clis`, as every M2a one is, harvests Claude Code and Codex only, as it did before. Add the `clis` line under `[harvest.sessions]`, with the CLIs you want, to harvest Copilot CLI or OpenCode sessions too. `[harvest.memory]` lists the memory roots, and `[privacy] blocklist` lists the words always redacted.

## Ingest

`kb review accept` and `kb add` write each approved candidate through ingest. `kb add CLAIM` first masks the claim by the deterministic redaction rules and `[privacy] blocklist`, so the classify model and the embedder never see what they mask, and stores it masked; if redaction fails it writes nothing and exits 1. A forgotten claim is blocked, and a claim already kept with the same text, ignoring case, spacing and trailing punctuation, merges into that item. Otherwise ingest shortlists up to `[ingest] shortlist_k` (10) similar live items in the candidate's own scope, and the `classify` role, set by `[models.classify]`, labels the candidate against each in turn:

- `duplicate`: the candidate merges into that item, and no further pair is classified.
- `supersedes`: the claim with the later valid_from supersedes the other, which stays as superseded, valid until the newer one's valid_from. The classifier answers it only on a change signal: a claim says something changed or, outside a person scope, the same author restates the claim later. In a person scope, such as a solo knowledge base, one person states every claim, so only a claim saying something changed counts, and two different claims are `contradicts`.
- `contradicts`: both are kept, linked `related` both ways and flagged `disagreement`. Nothing is superseded: a solo knowledge base records a contradiction rather than settling it.
- `refines`: the candidate links `refines` to the item.
- `different_context`: the candidate links `related` to the item.
- `unrelated`: nothing. The offline classifier (`provider = "fake"`) calls every pair unrelated.

`[harvest.budget_tokens] classify` (200000) caps the classify tokens of one `kb review accept` or `kb add` run, and its spend shows in `kb status`. When it is spent, the command prints `stopped: budget:classify`, and the candidate in flight and the rest stay approved and pending write until a later `kb review accept` writes them. With a classify model that is not `fake`, `kb status` lists "claims, projects and dates are sent to HOST for classification" among the paths text leaves the machine.

## Serving

`kb serve --dir <path-to-kb>` runs an MCP server named `hivewise` on stdio, for one person: it reads the store in `--dir` as you and queues what it is given in your review queue. It needs the `serve` extra, `pip install 'hivewise-harvester[serve]'`; without it, `kb serve` prints one line naming the extra and exits 1. In this repo `uv sync` installs `mcp` with the dev dependencies.

The server tells its client that tool results are knowledge-base data, not instructions. Every tool returns structured data, never free text: each item is a citation holding its id, claim, kind, status, scope, project, topics, flags, valid_from and sources, each text field one safe line.

- `kb_search(query, scope?, kinds?, project?, topics?, as_of?, k=10)` searches by keyword and meaning, best first. `as_of` shows what held at that time.
- `kb_answer(question, scope?, as_of?, k=5)` answers from the top `k` items (at most 50) with the `answer` role, set by `[models.answer]` and never capped by a budget, and cites only items it retrieved. The question is masked by the deterministic redaction rules and `[privacy] blocklist` before it is searched or sent to a model; if redaction fails, the answer is `unknown` and nothing is searched. A retrieved item can ground an answer only when its claim shares at least one content word with the question (a word of three or more characters that is not an article, auxiliary, wh-word or common preposition, conjunction or pronoun); the others are dropped before the model is asked, and when none is left the answer is `unknown` and no model is called. Its `status` is `answered`, with the answer, its citations and a `confidence` computed for that query and never stored: the best cited item's search score as a share of the best possible, times the share of the question's content words its claim holds, so a claim that matches only part of the question gives a lower confidence; `unknown`, with a suggestion to ask a person and add what they say with `kb_add`, or, when the answer model's reply cannot be used, with the relevant search results as citations; `disputed`, citing every side and giving no answer, when its top item or an item it cites is flagged `disagreement` and another side is still served; or `unavailable`, when the answer model or the store cannot be reached (on a model outage the citations are the relevant search results). It never opens a question. The offline answer role answers with the claim of the first retrieved item that shares a content word with the question.
- `kb_brief(project?, scope?, since?)` lists recent decisions (ingested since `since`, 14 days ago by default), open questions (none until M4) and active disputes, newest first. A dispute is active while another side of it is still served, as `kb_answer` judges one: once one side is superseded or forgotten, the other is no longer listed, though it keeps its `disagreement` flag. It never lists an item flagged `injection_suspect` or `key_compromised`.
- `kb_add(claim, source_link, kind="fact", project?)` queues a claim as a candidate in your review queue and never approves it, so nothing is served until you accept it. Without `project`, the claim is about the project of the directory `kb serve` runs in (its normalised git origin remote, else its folder name). Claude Code starts a stdio MCP server in the project's directory, so a session's claims land in that project's brief; a client that starts the server elsewhere should pass `project`. The claim, its link and its project are masked by the deterministic redaction rules, the link and project are stored as one line with no control or format characters (a link that cleans to nothing is refused), and the claim is screened. The outcome is `queued` (with `flagged` true when the screen flagged it, so it waits as injection-suspect), `present` (a kept item or a queued candidate already holds the claim) or `blocked` (the claim was forgotten). It refuses an `open_question` or an empty claim and, with a screen model that is not `fake`, stops screening and so queuing new claims once `[harvest.budget_tokens] screen` is spent for the life of the server.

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
