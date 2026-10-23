# Contributing to Hivewise

- Install uv, then `uv sync`. Python 3.12 is pinned in `.python-version`; use the uv-managed build so sqlite-vec can load.
- Run `uv run pytest`, `uv run ruff check .`, `uv run ruff format .` and `uv run mypy` before every commit.
- Every store adapter must pass `hivewise_core.testing.contract.StoreContract`.
- Design changes go through `docs/superpowers/specs/` first.
