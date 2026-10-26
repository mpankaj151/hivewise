# Hivewise

Self-hosted team knowledge base harvested from AI sessions, meetings, chat and agent memory, served to any LLM or agent over MCP and HTTP.

Status: M2a Harvest loop complete when CI is green. Next: M2b ingest and serving.

- Design: [docs/superpowers/specs/2026-10-10-hivewise-design.md](docs/superpowers/specs/2026-10-10-hivewise-design.md)
- Licence: Apache-2.0

This repo holds code only. Each team's knowledge lives in its own private store and never enters this repo.

## Harvesting

`kb harvest` reads your Claude Code and Codex session transcripts (or session-browser's summaries of them, when session-browser is installed) and your agent memory files. It puts each one through the privacy pipeline (filter, deterministic redaction, injection screen, extraction, model redaction) and queues the claims it finds as candidates. Nothing reaches the knowledge base until you accept it.

- `kb harvest` harvests every enabled source. `--source sessions` or `--source memory` (repeatable) harvests only those, `--limit N` sets the documents per batch, and `--dry-run` runs the pipeline and counts without writing anything.
- `kb review list` expires candidates left unreviewed longer than `review_expiry_days`, then lists the queue, one line per source document, and any expired documents.
- `kb review show TARGET` shows one document's candidates and their flags. A target is a document key, a document link or an item id.
- `kb review accept TARGET...` approves and writes the candidates. Injection-suspect ones are skipped unless you pass `--include-flagged`.
- `kb review reject ID...` discards candidates.
- `kb review edit ID` rewrites a candidate's `--claim`, `--kind` or `--topic` before you accept it.
- `kb review requeue TARGET` brings an expired document back into the queue.
- `kb status` shows per-source health, token spend, the queue and every path by which text leaves the machine.

A candidate can carry three flags:

- `injection_suspect`: its text looked like instructions to an AI. Accepting it needs `--include-flagged`.
- `low_confidence`: the extraction model was less sure than `[harvest] low_confidence`.
- `redaction_unverified`: the model redaction pass failed, ran out of budget or gave an answer that did not check out, so only the deterministic rules masked it.

In `kb.toml`, `[models.extract]`, `[models.redact]` and `[models.screen]` choose the model for each role (keep `provider = "fake"` to stay offline). `[harvest]` sets chunk size, the confidence threshold and review expiry, and `[harvest.budget_tokens]` caps the tokens each role may spend in one run (extract and screen 200000 each, redact 50000). A document that starts within budget is finished, so a run can overspend by one document, and a `fake` role is never capped. `[harvest.sessions]` holds where transcripts and session-browser live and how long a session must settle. `[harvest.memory]` lists the memory roots, and `[privacy] blocklist` lists the words always redacted.
