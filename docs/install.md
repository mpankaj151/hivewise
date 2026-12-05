# Installing Hivewise

**In short:** install Python 3.12 and uv, clone this repository (`<owner>/hivewise`), and run `uv sync` in it. No package is published yet, so a clone is the only way to install.

```sh
uv sync
uv run kb
```

`uv run kb` lists every command. Then try the README's [quick example](../README.md#try-it).

## What you need

| What | When |
| --- | --- |
| **Python 3.12** and **uv** | Always. Use the Python uv manages: the SQLite store loads the `sqlite-vec` extension, which some other Python builds cannot load. |
| **Linux or macOS** | For the git store, whose lock uses `flock`. |
| **git 2.54 or later** | For the git store and the tests. An older git is refused with `the git store needs git 2.54 or newer`. |
| **PostgreSQL 16 or later, with pgvector** | For the team server only. See [Postgres](reference.md#postgres) in the reference and in the [limits](limits.md#postgres). |
| **Docker** | For the Docker Compose setup, and to build the Kubernetes image. |

## Install

```sh
uv sync
```

This installs every Hivewise package, every extra below and the development tools (pytest, ruff, mypy) into `.venv`, at the versions locked in `uv.lock`. Run the tool with `uv run kb` (`uv run hive` is the same program). Keep each knowledge base in a folder outside the clone, named with `--dir`.

For a smaller install with no development tools, name the extras you need (the container image uses `--extra server`):

```sh
uv sync --locked --no-dev --package hivewise-harvester --extra serve --extra git
```

Then run `.venv/bin/kb`, since a plain `uv run` reinstalls the development tools.

## The extras

The tool itself, `hivewise-harvester`, includes the SQLite store, harvesting, review and the commands a member's machine uses with the team server. Each extra adds one part:

| Extra | Adds |
| --- | --- |
| `serve` | `kb serve`, the MCP server an agent runs. Without it, `kb serve` names the missing extra and exits 1. |
| `postgres` | The Postgres store, so the `kb` command can open the team's Postgres store directly, as a server operator does. |
| `git` | The git store, for `kb init --adapter git` and `kb store`. Needs git and Linux or macOS. |
| `server` | `kb server`, `kb worker` and `kb pilot`. Includes the Postgres store and MCP. |

## Running the tests

```sh
uv run pytest
```

This runs the whole suite. Tests that need Postgres, Helm or a Docker Compose stack skip unless you set them up, as below.

- **With Postgres** (about two hours in all): start Postgres with pgvector (CI uses `pgvector/pgvector:0.8.7-pg17`) and set `HIVEWISE_PG_DSN` to a connection string for one of its databases. [CONTRIBUTING.md](../CONTRIBUTING.md) has the commands for a local container.
- **Other skips:** the chart tests need `helm` v3.22.1 or v4.3.2 on `PATH`, and the Docker Compose test needs `HIVEWISE_COMPOSE_URL` pointing at its running stack (see CONTRIBUTING.md).
- **Without the slow git store tests:**

```sh
uv run pytest --deselect=adapters/git/tests
```

Use `--deselect`, not `--ignore`: `pyproject.toml` lists `adapters/git/tests` by name, and `--ignore` cannot drop a path listed that way.
