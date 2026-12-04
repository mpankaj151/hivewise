# Hivewise

Hivewise harvests knowledge from a team's AI sessions, meeting transcripts, Slack and agent memory into one self-improving knowledge base that any LLM or agent can query, over MCP and HTTP. A question is answered from the knowledge base first. When it cannot be answered, the asker opens a question, which stays open until new material fills it or a named expert answers.

Everything harvested passes a privacy pipeline (deterministic redaction, an injection screen, extraction and model redaction) before a person sees it, and nothing reaches the knowledge base until a person accepts it. Contradictions are classified at ingest: a change supersedes, a different context keeps both, and a real disagreement becomes a dispute for the topic's owner to rule on. Scopes (a person, a team, an org) decide who reads what. `kb forget` erases an item or a person, and its report lists what lies out of its reach.

Hivewise is self-hosted, and you bring your own models: the offline rules, any OpenAI-compatible server (Ollama or vLLM, say), or Claude through Anthropic's API. This repository holds code only. Each team's knowledge lives in its own private store and never enters it.

## Status

This is version `1.0.0rc1`, a release candidate.

- The live pilot has not run. Its runbook is [docs/pilot/m4-pilot-runbook.md](docs/pilot/m4-pilot-runbook.md).
- Nothing is published to a registry: no package on PyPI, no container image and no Helm chart repository. Install from a clone of the repository.

## Three tiers

**Solo.** One person on their own machine. The `kb` CLI harvests your sessions and memory files into a SQLite store (or a git store, which can keep a copy in a directory your other machines clone), and `kb serve` gives your agents the knowledge base over MCP on stdio. See [docs/install.md](docs/install.md), then the quick start below.

**Team, with Docker Compose.** `kb server` runs over Postgres with pgvector: browser sign-in through your OIDC issuer, the HTTP API and MCP for agents and bots, and a Slack app. `kb worker` reads the team's meetings and Slack channels and sends notices. Members' installs push what they accept to the server. See [Team tier with Docker Compose](docs/reference.md#team-tier-with-docker-compose) in the reference.

**Kubernetes.** A Helm chart runs one server pod and, when you enable it (it is off by default), one worker pod over your own Postgres, from an image you build. See [docs/deploy-kubernetes.md](docs/deploy-kubernetes.md).

## Solo quick start

From a clone of the repository, with Python 3.12 and uv (see [docs/install.md](docs/install.md)):

```sh
uv sync
uv run kb init --dir ../kb
uv run kb add "Deploys are tagged by the release captain" --dir ../kb
uv run kb search "who tags the deploys" --dir ../kb
```

`kb init` writes `kb.toml`, an empty SQLite store and this device's signing key in `../kb`, outside the clone. Every model role starts as `fake`, the offline rules, so no model call leaves the machine until you name a provider in `kb.toml`. Next, `uv run kb harvest --dir ../kb` reads your AI sessions (Claude Code, Codex, Copilot CLI and OpenCode) and your memory files into a review queue, `uv run kb review list --dir ../kb` shows it, and `uv run kb status --dir ../kb` lists every path by which text leaves the machine. To give an agent the knowledge base, see [Serving](docs/reference.md#serving) in the reference.

## Documentation

- [The reference](docs/reference.md): every command, setting and behaviour.
- [Installing](docs/install.md): what you need, the extras, and running the tests.
- [Limits](docs/limits.md): what Hivewise does not do, and what to do about it.
- [Deploying on Kubernetes](docs/deploy-kubernetes.md).
- [Upgrading a store made before 1.0](docs/upgrading-from-pre-releases.md).
- [Security policy](SECURITY.md): how to report a vulnerability.
- [Contributing](CONTRIBUTING.md).
- [The design](docs/superpowers/specs/2026-10-10-hivewise-design.md). Beside it, `docs/superpowers` holds each milestone's plan and its record.

## Licence

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
