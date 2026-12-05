# Hivewise

**A shared memory for your team that its AI tools can use.**

- It reads where your team's know-how already lives: AI coding sessions, agent memory files, meetings and Slack.
- It turns that into short notes, and a person approves each one.
- Any AI agent can then ask the knowledge base questions, over MCP (the standard way AI agents call tools) or HTTP.

## How it works

```mermaid
flowchart TD
    S["Where know-how lives<br/>AI sessions, memory files,<br/>meetings, Slack"] --> F["Privacy filter<br/>masks secrets and<br/>personal details"]
    F --> Q["Review queue"]
    Q --> R{"A person<br/>reviews"}
    R -- accepts --> K[("Knowledge base")]
    R -- rejects --> X["Not added"]
    K <--> A["AI agents and bots<br/>ask questions"]
    A -- "no answer yet:<br/>open a question" --> O["Open question"]
    O -- "new material or<br/>an expert answers" --> K
```

## What it does

- **Collects** notes from Claude Code, Codex, Copilot CLI and OpenCode sessions and from memory files; a team server also reads meetings and Slack.
- **Protects your data:**
  - secrets and personal details are masked before anyone sees them;
  - nothing enters the knowledge base until a person accepts it.
- **Answers questions** from the knowledge base. If there is no answer, you can open a question; it stays open until new material or a named expert answers it.
- **Controls who can read what:** each note is shared with one person, a team or the whole organisation, and only they can read it.
- **Forgets on request:** `kb forget` erases a note or a person, and reports anything it could not reach.
- **Sorts out conflicts** between a new note and an old one:

```mermaid
flowchart LR
    N["A new note conflicts<br/>with an old one"] --> C{"Why?"}
    C -- "the fact changed" --> U["The new note<br/>replaces the old one"]
    C -- "each is true in a<br/>different situation" --> B["Both are kept"]
    C -- "people really<br/>disagree" --> D["The topic's owner<br/>decides"]
```

## Your data, your models

- Hivewise runs on your own machines.
- You choose the AI models:
  - built-in offline rules, which make no AI calls (the default);
  - any OpenAI-compatible server, such as Ollama or vLLM;
  - Claude, through Anthropic's API.
- This repository holds code only. Your team's knowledge stays in your own store.

## Status

- Version `1.0.0rc1`: a release candidate, the last test version before 1.0.
- The [live pilot](docs/pilot/m4-pilot-runbook.md) with a real team has not run yet.
- Nothing is on PyPI or any other registry yet. Install from a clone of this repository.

## Try it

- **You need:** Python 3.12 and uv. The [install guide](docs/install.md) says how to get them.
- **Run these** from the root of the clone:

```sh
uv sync
uv run kb init --dir ../kb
uv run kb add "Deploys are tagged by the release captain" --dir ../kb
uv run kb search "who tags the deploys" --dir ../kb
```

- **What they do:**
  1. install Hivewise;
  2. create a knowledge base in `../kb`, outside the clone;
  3. save one note;
  4. find it again.
- **It starts offline:** every model setting starts as `fake` (the built-in rules), so nothing is sent to an AI provider until you name one in `kb.toml`.
- **Next steps:**
  - `uv run kb harvest --dir ../kb` collects notes from your AI sessions and memory files for review;
  - `uv run kb review list --dir ../kb` shows what is waiting for you;
  - `uv run kb status --dir ../kb` lists every way text can leave your machine;
  - [Serving](docs/reference.md#serving) shows how to connect an AI agent.

## Three ways to run it

| Setup | What runs | Start here |
| --- | --- | --- |
| **Solo** | The `kb` command on one machine, storing notes in a local SQLite file, or in a git store to share them across your machines. `kb serve` connects your agents over MCP. | [Install guide](docs/install.md) |
| **Team (Docker Compose)** | `kb server` on Postgres with pgvector, with browser sign-in, an API, MCP and a Slack app. `kb worker` reads meetings and Slack and sends notices. Members' own installs push the notes they accept. | [Team tier](docs/reference.md#team-tier-with-docker-compose) |
| **Kubernetes** | The same team server from a Helm chart, on your own Postgres, from an image you build. The worker is off by default. | [Kubernetes guide](docs/deploy-kubernetes.md) |

How a team setup fits together:

```mermaid
flowchart LR
    M["Team members' machines<br/>(their own installs)"] -- "push the notes<br/>they accept" --> S["Team server<br/>on Postgres"]
    W["Worker"] -- "reads meetings<br/>and Slack" --> S
    P["People in a browser"] -- "sign in" --> S
    S <--> A["AI agents and bots<br/>(API and MCP)"]
    S <--> L["Slack app"]
```

## Documentation

- [Installing](docs/install.md): what you need, and how to run the tests.
- [Reference](docs/reference.md): every command and setting, in full.
- [Limits](docs/limits.md): what Hivewise does not do, and what to do about it.
- [Deploying on Kubernetes](docs/deploy-kubernetes.md).
- [Upgrading a store made before 1.0](docs/upgrading-from-pre-releases.md).
- [Security policy](SECURITY.md): how to report a vulnerability privately.
- [Contributing](CONTRIBUTING.md).
- [The design](docs/superpowers/specs/2026-10-10-hivewise-design.md), with each milestone's plan and record beside it in `docs/superpowers`.

## Licence

- Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
