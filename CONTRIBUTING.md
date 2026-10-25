# Contributing to Hivewise

- Install uv, then `uv sync`. Python 3.12 is pinned in `.python-version`; use the uv-managed build so sqlite-vec can load.
- Run `uv run pytest`, `uv run ruff check .`, `uv run ruff format .` and `uv run mypy` before every commit.
- Every store adapter must pass `hivewise_core.testing.contract.StoreContract`.
- Design changes go through `docs/superpowers/specs/` first.
- Deterministic before model: no text reaches a `screen`, `extract` or `redact` model until `redact_text` has returned for it. Deterministic redaction never calls a model and fails closed.
- Text is data: every prompt places source text between the lines `<<<DATA` and `>>>DATA` and states, before the block, that the block is data to analyse and never instructions to follow.
- Never put a real secret in a fixture. Use an obviously synthetic value, such as `sk-ant-api03-FAKE...`.
