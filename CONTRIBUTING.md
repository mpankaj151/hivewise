# Contributing to Hivewise

- Install uv, then `uv sync`. Python 3.12 is pinned in `.python-version`; use the uv-managed build so sqlite-vec can load.
- Run `uv run pytest`, `uv run ruff check .`, `uv run ruff format .` and `uv run mypy` before every commit. `uv sync` installs `mcp` with the dev dependencies, so the MCP server tests run too.
- CI also runs the eval gates: `uv run python -m hivewise_evals --threshold 1.0` (recall@5 on the seed fixture and the privacy suite) and `uv run python -m hivewise_evals --suite corpus` (golden corpus v1, which `--suite all` leaves out). The corpus gates redaction recall 1.0, prescreen recall 1.0 and zero followed injections, and records recall@5, screen false positives and dedupe precision. Run both before changing the privacy pipeline, ingest, serving or a connector.
- Every store adapter must pass `hivewise_core.testing.contract.StoreContract` and `hivewise_core.testing.scope_leaks.ScopeLeakContract`: subclass each in the adapter's tests and override the `store` fixture. A scope-leak failure is a leak, fixed in the module that owns the rule, never in the contract.
- Design changes go through `docs/superpowers/specs/` first.
- Deterministic before model: no text reaches a `screen`, `extract` or `redact` model until `redact_text` has returned for it. Deterministic redaction never calls a model and fails closed.
- Text is data: every prompt places source text between the lines `<<<DATA` and `>>>DATA` and states, before the block, that the block is data to analyse and never instructions to follow.
- Never put a real secret in a fixture. Use an obviously synthetic value, such as `sk-ant-api03-FAKE...`.
