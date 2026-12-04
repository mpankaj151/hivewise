# Installing Hivewise

No package is published, so Hivewise is installed from a clone of the repository, `<owner>/hivewise`.

## What you need

- **Python 3.12**, pinned in `.python-version`, and **uv**. Use the Python build uv manages: the SQLite store loads the `sqlite-vec` extension, which some other builds of Python cannot load.
- **A POSIX system** (Linux or macOS) for the git store, whose lock is `flock`.
- **git 2.54 or later** on `PATH`, for the git store and for the test suite. An older git is refused with `the git store needs git 2.54 or newer`.
- **PostgreSQL 16 or later with pgvector**, for the team tier only. See [Postgres](reference.md#postgres) in the reference and [Postgres](limits.md#postgres) in the limits.
- **Docker**, for the Compose tier and to build the image the Kubernetes chart runs.

## Install

From the root of the clone:

```sh
uv sync
```

`uv sync` installs every package of the workspace, every extra below and the development tools (pytest, ruff, mypy) into `.venv`, from the locked versions in `uv.lock`. `uv run kb` then runs the CLI, and with no arguments lists its commands; `uv run hive` is the same program under another name. Keep each knowledge base in a directory outside the clone, named with `--dir`: the repository holds code only.

To install the CLI with only the extras you need, and no development tools, name them, as the image does with `server`:

```sh
uv sync --locked --no-dev --package hivewise-harvester --extra serve --extra git
```

Then run `.venv/bin/kb`: a plain `uv run` installs the development group again.

## The extras

The CLI is the package `hivewise-harvester`. On its own it holds the SQLite store, harvesting, review and the remote commands of a member machine. Each extra adds one part:

- **`serve`** adds the MCP library, for `kb serve`, the stdio MCP server an agent runs. Without it `kb serve` prints the extra's name and exits 1.
- **`postgres`** adds the Postgres store (`hivewise-postgres`, with psycopg and pgvector), so the CLI can open the team store, as its operator does.
- **`git`** adds the git store (`hivewise-git`), for `kb init --adapter git` and `kb store`. It needs git and a POSIX system, as above.
- **`server`** adds `kb server`, `kb worker` and `kb pilot` (`hivewise-server`). It brings the `postgres` extra's store and the MCP library with it.

## Running the tests

The full suite, with Postgres, takes about two hours in one run. Without `HIVEWISE_PG_DSN` every Postgres test skips, so this runs the suite without Postgres:

```sh
uv run pytest
```

To run the Postgres tests too, start a server with pgvector (CI runs `pgvector/pgvector:0.8.7-pg17`) and set `HIVEWISE_PG_DSN` to a DSN for one of its databases before `uv run pytest`. [CONTRIBUTING.md](../CONTRIBUTING.md) gives the commands for a local container.

The chart tests skip unless `helm` v3.22.1 or v4.3.2 is on `PATH`, and the Compose end-to-end test skips unless `HIVEWISE_COMPOSE_URL` names its running stack (see CONTRIBUTING.md).

The git store's tests are the slowest. To run everything else:

```sh
uv run pytest --deselect=adapters/git/tests
```

Use `--deselect`, never `--ignore`: the test paths in `pyproject.toml` name `adapters/git/tests` directly, and `--ignore` leaves a path named that way in the run.
