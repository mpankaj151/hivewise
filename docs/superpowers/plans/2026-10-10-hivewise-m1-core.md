# Hivewise M1 Core Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A working Hivewise core that runs fully offline: the item schema, the store interface with a contract test suite, an in-memory reference adapter, the SQLite adapter, the model layer with a deterministic fake provider, a minimal `kb` CLI, and an eval harness that pins recall@5 at 1.0 on a 20-item seed fixture.

**Architecture:** A uv workspace of four packages. `core` holds the pydantic item schema, the `Store` protocol, the contract suite and a reference in-memory adapter that the suite is developed against. `adapters/sqlite` implements `Store` on SQLite with FTS5 for keyword search and sqlite-vec for vectors, fused by reciprocal rank fusion inside the store. `harvester` holds the `kb` CLI. `evals` holds the seed fixture and the recall metric. Every later milestone builds on these interfaces, so their names and types are fixed here.

**Tech Stack:** Python 3.12 (uv-managed build), uv workspace, pydantic 2.14, python-ulid 4, rfc8785 0.1, sqlite-vec 0.1.9, SQLite FTS5, httpx, typer 0.27, pytest, ruff, mypy.

**Spec:** `docs/superpowers/specs/2026-10-10-hivewise-design.md` (sections "Item schema", "Status lifecycle", "Withdrawal", "Store adapter interface", "Serving" > Retrieval, "Error handling", "Evaluation and testing", "Repo layout", "Milestones" > M1).

## Global Constraints

- Python `>=3.12`. Use the uv-managed interpreter (`uv python install 3.12`): the macOS system and pyenv builds on this machine ship `sqlite3` without `enable_load_extension`, so sqlite-vec cannot load there. Verified on 2026-10-10: uv's cpython 3.12.12 has `loadext True`, SQLite 3.50.4 with `ENABLE_FTS5`, and sqlite-vec v0.1.9 loads.
- Stack from the spec: pydantic v2, pytest, ruff and mypy, sqlite-vec plus SQLite FTS5. Everything in M1 runs offline; no network in tests.
- Licence Apache-2.0 (D22). Name Hivewise (D21). CLI is `kb`, with `hive` as an alias.
- Item id is a ULID assigned at creation and never changes (D29). `schema_version` is an integer, `1` in M1.
- `content_hash` is `sha256` of the normalised claim plus scope. Normalisation: Unicode NFKC, casefold, collapse whitespace, strip trailing punctuation.
- The signed core is the canonical JSON (RFC 8785) of exactly these fields: `id, schema_version, kind, claim, topics, project, scope, author, valid_from, valid_from_explicit, sources, extraction_confidence, approval, question`. After approval it is immutable.
- Source excerpts are capped at 280 characters by default.
- `trust` and `extraction_confidence` lie between 0 and 1.
- The audit log holds item ids only, never claim text or hashes.
- Candidates are unserved until `insert` writes them. `insert` is idempotent by id: same signed fields is a no-op, different signed fields is a rejection, never an overwrite.
- The scope filter runs inside each retrieval query, keyword and vector alike, before fusion, on every adapter. `get`, `search` and `history` never return a link whose other end the reader cannot read.
- Tombstones are an HMAC, keyed by the per-KB secret, over `content_hash` plus an author key. The audit log and tombstones never hold claim text.
- Auto-approve exists only as a test fixture enabled by `HIVEWISE_TEST=1`. In M1 the only approver is an explicit `approve(id, approver)` call or the solo person running `kb add`.
- Commit after every task with the attribution line `Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>`.

## Review Focus

1. Two claims that differ only in case, surrounding whitespace, internal runs of whitespace or a trailing full stop must share one `content_hash`; a reviewer editing a candidate's capitalisation must not create a second item. Pinned in Task 2.
2. A reader whose scopes exclude an item's scope must get `None` from `get`, nothing from `search` even on an exact claim match, and no entry for it in another item's `history`. Pinned in Task 4 and run against SQLite in Task 10.
3. A push resent after a lost acknowledgement must be a no-op, and a push with the same id but a changed claim must be rejected and leave the stored row untouched. Pinned in Task 4.
4. Opening an existing store with an embedder whose model id or dimension differs from the one recorded in KBMeta must raise before any read or write, never silently mix vectors. Pinned in Task 9.
5. After `forget`, the claim must be absent from `get`, keyword search and vector search, a re-add by the same author must be rejected by the tombstone, and an identical claim by a different author must be accepted. Pinned in Task 7, run against SQLite in Task 10, and end to end at the CLI in Task 11.

---

## File Structure

A uv workspace. Each package has its own `pyproject.toml`; the root `pyproject.toml` lists the members and shared dev tools. Package names are the distribution names; the import names are the same with underscores.

```
pyproject.toml                       workspace root: members, ruff, mypy, pytest config
.python-version                      3.12
.github/workflows/ci.yml             ruff, mypy, pytest, evals gate
core/pyproject.toml                  hivewise-core
core/hivewise_core/__init__.py
core/hivewise_core/schema.py         enums, Scope, Author, Source, Approval, QuestionCore, SignedCore, Item, normalisation, content_hash, canonical JSON, JSON Schema export
core/hivewise_core/records.py        AuditEvent, Tombstone, ConnectorState, KBMeta, keyed_hash, author_keys
core/hivewise_core/store.py          Reader, SearchQuery, SearchHit, HistoryEntry, InsertOutcome, ErasureReport, Capabilities, Store protocol
core/hivewise_core/errors.py         HivewiseError, StoreError, IdConflict, NotFound, EmbedderMismatch, CandidateError
core/hivewise_core/ranking.py        reciprocal_rank_fusion, boost (shared by both adapters)
core/hivewise_core/memory_store.py   reference in-memory Store, developed against the contract suite
core/hivewise_core/models.py         Embedder and Completer protocols, FakeEmbedder, FakeCompleter, OpenAICompatibleEmbedder
core/hivewise_core/config.py         kb.toml loading, Config, build_embedder
core/hivewise_core/testing/__init__.py
core/hivewise_core/testing/contract.py  StoreContract: the parametrised test class every adapter subclasses
core/hivewise_core/testing/factories.py make_item and friends for tests
core/tests/test_schema.py
core/tests/test_records.py
core/tests/test_ranking.py
core/tests/test_memory_store.py      subclasses StoreContract with the memory store
core/tests/test_models.py
core/tests/test_config.py
adapters/sqlite/pyproject.toml       hivewise-sqlite
adapters/sqlite/hivewise_sqlite/__init__.py
adapters/sqlite/hivewise_sqlite/migrations/0001_init.sql
adapters/sqlite/hivewise_sqlite/connection.py   open, load sqlite-vec, apply migrations, meta checks
adapters/sqlite/hivewise_sqlite/store.py        SqliteStore implementing Store
adapters/sqlite/hivewise_sqlite/rows.py         Item <-> row (de)serialisation
adapters/sqlite/tests/test_connection.py
adapters/sqlite/tests/test_sqlite_store.py     subclasses StoreContract with SqliteStore
harvester/pyproject.toml             hivewise-harvester, scripts kb and hive
harvester/hivewise_harvester/__init__.py
harvester/hivewise_harvester/cli.py  kb init, kb add, kb search, kb status
harvester/hivewise_harvester/solo.py open the solo store and reader from a kb.toml directory
harvester/tests/test_cli.py          end-to-end init -> add -> search offline
evals/pyproject.toml                 hivewise-evals
evals/hivewise_evals/__init__.py
evals/hivewise_evals/seed/items.jsonl    20 items
evals/hivewise_evals/seed/queries.jsonl  20 exact-text queries
evals/hivewise_evals/recall.py       load seed into a store, run queries, recall@k
evals/hivewise_evals/__main__.py     python -m hivewise_evals --threshold 1.0
evals/tests/test_recall.py
```

Interface ownership. `Store` (Task 3) is the M1 subset of the spec's interface: items, candidates, merge, state, links, get, search, neighbours, history, forget, cursors, audit, tombstones, meta and capabilities. The spec's M3 operations (keys, tokens, disputes, votes, questions, `forget_person`) are added in M3 as further protocols that `Store` extends; nothing in M1 reserves their names. Both adapters share `ranking.py` so keyword-and-vector fusion is identical everywhere, which is what makes the contract suite's ranking tests adapter-independent.

---

### Task 1: Scaffold the workspace and CI

**Files:**
- Create: `pyproject.toml`, `.python-version`, `core/pyproject.toml`, `core/hivewise_core/__init__.py`, `core/tests/test_smoke.py`, `adapters/sqlite/pyproject.toml`, `adapters/sqlite/hivewise_sqlite/__init__.py`, `harvester/pyproject.toml`, `harvester/hivewise_harvester/__init__.py`, `evals/pyproject.toml`, `evals/hivewise_evals/__init__.py`, `.github/workflows/ci.yml`, `CONTRIBUTING.md`, `NOTICE`
- Modify: `README.md`, `.gitignore`

**Interfaces:**
- Consumes: nothing.
- Produces: the workspace every later task installs into with `uv sync`; the command `uv run pytest` runs every package's tests from the root; `uv run ruff check .`, `uv run ruff format --check .` and `uv run mypy` run from the root.

- [ ] **Step 1: Pin the interpreter and write the root project file**

```bash
cd /Users/nehamodi/Documents/Projects/personal-projects/self/hivewise
uv python install 3.12
echo "3.12" > .python-version
```

`pyproject.toml`:

```toml
[project]
name = "hivewise-workspace"
version = "0.0.0"
description = "Hivewise monorepo root (not published)"
requires-python = ">=3.12"
dependencies = []

[tool.uv]
package = false

[tool.uv.workspace]
members = ["core", "adapters/sqlite", "harvester", "evals"]

[tool.uv.sources]
hivewise-core = { workspace = true }
hivewise-sqlite = { workspace = true }
hivewise-harvester = { workspace = true }
hivewise-evals = { workspace = true }

[dependency-groups]
dev = [
  "pytest>=8.3",
  "ruff>=0.9",
  "mypy>=1.14",
  "hivewise-core",
  "hivewise-sqlite",
  "hivewise-harvester",
  "hivewise-evals",
]

[tool.pytest.ini_options]
testpaths = ["core/tests", "adapters/sqlite/tests", "harvester/tests", "evals/tests"]
addopts = "-q"

[tool.ruff]
line-length = 100
target-version = "py312"

[tool.ruff.lint]
select = ["E", "F", "I", "B", "UP", "SIM"]

[tool.mypy]
python_version = "3.12"
strict = true
packages = ["hivewise_core", "hivewise_sqlite", "hivewise_harvester", "hivewise_evals"]
mypy_path = "core:adapters/sqlite:harvester:evals"

[[tool.mypy.overrides]]
module = ["sqlite_vec", "rfc8785"]
ignore_missing_imports = true
```

- [ ] **Step 2: Write the four package project files**

`core/pyproject.toml`:

```toml
[project]
name = "hivewise-core"
version = "0.1.0"
description = "Hivewise core: schema, store interface, contract suite, model layer"
requires-python = ">=3.12"
license = "Apache-2.0"
dependencies = [
  "pydantic>=2.11,<3",
  "python-ulid>=3,<5",
  "rfc8785>=0.1.4,<0.2",
  "httpx>=0.27,<1",
]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["hivewise_core"]
```

`adapters/sqlite/pyproject.toml`:

```toml
[project]
name = "hivewise-sqlite"
version = "0.1.0"
description = "Hivewise store adapter for SQLite with FTS5 and sqlite-vec"
requires-python = ">=3.12"
license = "Apache-2.0"
dependencies = [
  "hivewise-core",
  "sqlite-vec>=0.1.9,<0.2",
]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["hivewise_sqlite"]
```

`harvester/pyproject.toml`:

```toml
[project]
name = "hivewise-harvester"
version = "0.1.0"
description = "Hivewise member-side harvester and kb CLI"
requires-python = ">=3.12"
license = "Apache-2.0"
dependencies = [
  "hivewise-core",
  "hivewise-sqlite",
  "typer>=0.15,<1",
]

[project.scripts]
kb = "hivewise_harvester.cli:app"
hive = "hivewise_harvester.cli:app"

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["hivewise_harvester"]
```

`evals/pyproject.toml`:

```toml
[project]
name = "hivewise-evals"
version = "0.1.0"
description = "Hivewise evaluation harness: seed fixture and metrics"
requires-python = ">=3.12"
license = "Apache-2.0"
dependencies = [
  "hivewise-core",
  "hivewise-sqlite",
]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["hivewise_evals"]
```

Each `__init__.py` contains one line: `"""Hivewise <package> package."""` with the package name filled in, for example `"""Hivewise core package."""`.

- [ ] **Step 3: Write the smoke test**

`core/tests/test_smoke.py`:

```python
import hivewise_core


def test_package_imports() -> None:
    assert hivewise_core.__doc__ == "Hivewise core package."
```

- [ ] **Step 4: Sync and run every tool**

Run:

```bash
uv sync
uv run python -c "import sqlite3; c = sqlite3.connect(':memory:'); c.enable_load_extension(True); import sqlite_vec; sqlite_vec.load(c); print(c.execute('select vec_version()').fetchone()[0])"
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy
```

Expected: the vec version line prints `v0.1.9`; pytest reports `1 passed`; ruff and mypy report no errors. If the vec check fails with "enable_load_extension" missing, the wrong interpreter is active: run `uv python pin 3.12` and `uv sync --reinstall`.

- [ ] **Step 5: Write CI, contributor notes and third-party notice**

`.github/workflows/ci.yml`:

```yaml
name: ci
on:
  push:
    branches: [main]
  pull_request:
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
        with:
          python-version: "3.12"
      - run: uv sync
      - run: uv run ruff check .
      - run: uv run ruff format --check .
      - run: uv run mypy
      - run: uv run pytest
      - run: uv run python -m hivewise_evals --threshold 1.0
```

The last step fails until Task 12 exists. Add it now so the gate is visible, and expect the first CI run to be red on that single step only.

`CONTRIBUTING.md`:

```markdown
# Contributing to Hivewise

- Install uv, then `uv sync`. Python 3.12 is pinned in `.python-version`; use the uv-managed build so sqlite-vec can load.
- Run `uv run pytest`, `uv run ruff check .`, `uv run ruff format .` and `uv run mypy` before every commit.
- Every store adapter must pass `hivewise_core.testing.contract.StoreContract`.
- Design changes go through `docs/superpowers/specs/` first.
```

`NOTICE`:

```
Hivewise
Copyright 2026 Hivewise contributors

Licensed under the Apache License, Version 2.0.

Third-party notices are added here as code is vendored.
```

Append to `.gitignore`:

```
.venv/
*.sqlite
*.sqlite-journal
*.sqlite-wal
*.sqlite-shm
kb.toml
```

Replace the "Status" line in `README.md` with: `Status: M1 Core in progress. See docs/superpowers/plans/2026-10-10-hivewise-m1-core.md.`

- [ ] **Step 6: Commit**

```bash
git add -A
git commit -m "chore: scaffold uv workspace, CI and contributor notes

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 2: Item schema

**Files:**
- Create: `core/hivewise_core/schema.py`, `core/hivewise_core/errors.py`, `core/tests/test_schema.py`

**Interfaces:**
- Consumes: nothing.
- Produces, all in `hivewise_core.schema`:
  - `SCHEMA_VERSION: int = 1`, `EXCERPT_MAX: int = 280`
  - `class Kind(StrEnum)`: `FACT = "fact"`, `DECISION = "decision"`, `HOW_TO = "how-to"`, `PREFERENCE = "preference"`, `OPEN_QUESTION = "open_question"`
  - `class Status(StrEnum)`: `CANDIDATE, EXPIRED, REMOVED, ACTIVE, CONTESTED, DISPUTED, SUPERSEDED, RETRACTED, HELD, ANSWERED` with lowercase values
  - `LIVE_STATUSES: frozenset[Status]` = active, contested, disputed; `SERVABLE_STATUSES` = the same three
  - `class LinkType(StrEnum)`: `SUPERSEDES, REFINES, DISPUTES, ANSWERS, DUPLICATE_OF, RELATED`
  - `class Scope(BaseModel)`: `kind: Literal["person", "team", "org"]`, `id: str`; `str(scope) == "team:platform"`; `Scope.parse("team:platform")`
  - `class Author(BaseModel)`: `person_id: str | None`, `display_name: str`, `harvester_id: str`
  - `class Source(BaseModel)`: `type: str`, `link: str`, `excerpt: str | None`, `captured_at: datetime`
  - `class Approval(BaseModel)`: `approver: str`, `approved_at: datetime`
  - `class QuestionCore(BaseModel)`: `asked_by: str`, `asked_at: datetime`, `origin_link: str`
  - `class SignedCore(BaseModel)`: the fourteen signed fields
  - `class Link(BaseModel)`: `type: LinkType`, `to_id: str`
  - `class MergedSource(BaseModel)`: `entry_id: str`, `item_id: str`, `author: Author`, `content_hash: str`, `signer_key_id: str | None`, `ingested_at: datetime`, `source: Source`
  - `class Corroboration(BaseModel)`: `entry_id: str`, `person_id: str`, `signer_key_id: str | None`, `ingested_at: datetime`
  - `class QuestionState(BaseModel)`: `assigned_expert: str | None`, `escalations: list[datetime]`, `proposed_answers: list[str]`, `answered_by: str | None`, `closed_at: datetime | None`
  - `class Item(BaseModel)`: `core: SignedCore`, `signature: str | None`, `signer_key_id: str | None`, `status: Status`, `valid_to: datetime | None`, `links: list[Link]`, `merged_sources: list[MergedSource]`, `corroborated_by: list[Corroboration]`, `trust: float`, `flags: list[str]`, `ingested_at: datetime | None`, `question_state: QuestionState | None`; computed `content_hash: str`
  - `normalise_claim(claim: str) -> str`, `content_hash(claim: str, scope: Scope) -> str`, `canonical_signed_json(core: SignedCore) -> bytes`, `new_item_id() -> str`, `item_json_schema() -> dict[str, Any]`
  - In `hivewise_core.errors`: `HivewiseError(Exception)`, `StoreError(HivewiseError)`, `NotFound(StoreError)`, `IdConflict(StoreError)`, `CandidateError(StoreError)`, `EmbedderMismatch(StoreError)`, `ConfigError(HivewiseError)`

- [ ] **Step 1: Write the failing tests**

`core/tests/test_schema.py`:

```python
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from hivewise_core.schema import (
    EXCERPT_MAX,
    SCHEMA_VERSION,
    Approval,
    Author,
    Item,
    Kind,
    Link,
    LinkType,
    QuestionCore,
    Scope,
    SignedCore,
    Source,
    Status,
    canonical_signed_json,
    content_hash,
    item_json_schema,
    new_item_id,
    normalise_claim,
)

T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)


def core(**overrides: object) -> SignedCore:
    base: dict[str, object] = dict(
        id=new_item_id(),
        schema_version=SCHEMA_VERSION,
        kind=Kind.FACT,
        claim="Deploys happen on Tuesday.",
        topics=["deploys"],
        project=None,
        scope=Scope(kind="team", id="platform"),
        author=Author(person_id="p1", display_name="Alice", harvester_id="h1"),
        valid_from=T0,
        valid_from_explicit=False,
        sources=[Source(type="session", link="s://1", excerpt="deploys on tuesday", captured_at=T0)],
        extraction_confidence=0.9,
        approval=Approval(approver="p1", approved_at=T0),
        question=None,
    )
    base.update(overrides)
    return SignedCore(**base)  # type: ignore[arg-type]


def test_new_item_id_is_a_26_char_ulid() -> None:
    a, b = new_item_id(), new_item_id()
    assert len(a) == 26 and a != b


def test_scope_round_trips_through_string() -> None:
    s = Scope(kind="team", id="platform")
    assert str(s) == "team:platform"
    assert Scope.parse("team:platform") == s


@pytest.mark.parametrize(
    "variant",
    [
        "deploys happen on tuesday",
        "DEPLOYS HAPPEN ON TUESDAY.",
        "  Deploys   happen on\tTuesday!  ",
        "Deploys happen on Tuesday...",
        "Deploys happen on Tuesday\u00a0.",
    ],
)
def test_normalise_claim_collapses_case_whitespace_and_trailing_punctuation(variant: str) -> None:
    assert normalise_claim(variant) == "deploys happen on tuesday"


def test_normalise_claim_keeps_internal_punctuation() -> None:
    assert normalise_claim("Retention is 30 days, not 90.") == "retention is 30 days, not 90"


def test_content_hash_depends_on_scope() -> None:
    a = content_hash("Deploys happen on Tuesday.", Scope(kind="team", id="platform"))
    b = content_hash("deploys happen on tuesday", Scope(kind="team", id="platform"))
    c = content_hash("Deploys happen on Tuesday.", Scope(kind="team", id="finance"))
    assert a == b
    assert a != c
    assert len(a) == 64


def test_item_content_hash_is_computed_and_serialised() -> None:
    item = Item(core=core(), status=Status.CANDIDATE)
    assert item.content_hash == content_hash(item.core.claim, item.core.scope)
    assert item.model_dump(mode="json")["content_hash"] == item.content_hash


def test_canonical_json_is_stable_under_key_order_and_whitespace() -> None:
    c = core()
    first = canonical_signed_json(c)
    second = canonical_signed_json(SignedCore.model_validate_json(c.model_dump_json(indent=2)))
    assert first == second
    assert first.startswith(b'{"approval":')


def test_canonical_json_changes_when_a_signed_field_changes() -> None:
    c = core()
    assert canonical_signed_json(c) != canonical_signed_json(c.model_copy(update={"claim": "x"}))


def test_managed_fields_default_and_trust_is_bounded() -> None:
    item = Item(core=core(), status=Status.CANDIDATE)
    assert item.trust == 0.5 and item.links == [] and item.flags == [] and item.ingested_at is None
    with pytest.raises(ValidationError):
        Item(core=core(), status=Status.ACTIVE, trust=1.5)


def test_valid_to_must_not_precede_valid_from() -> None:
    with pytest.raises(ValidationError):
        Item(core=core(), status=Status.SUPERSEDED, valid_to=T0 - timedelta(days=1))
    Item(core=core(), status=Status.SUPERSEDED, valid_to=T0)


def test_item_cannot_supersede_itself() -> None:
    c = core()
    with pytest.raises(ValidationError):
        Item(core=c, status=Status.ACTIVE, links=[Link(type=LinkType.SUPERSEDES, to_id=c.id)])


def test_excerpt_is_capped() -> None:
    with pytest.raises(ValidationError):
        Source(type="session", link="s://1", excerpt="x" * (EXCERPT_MAX + 1), captured_at=T0)


def test_datetimes_must_be_timezone_aware() -> None:
    with pytest.raises(ValidationError):
        core(valid_from=datetime(2026, 10, 1, 9, 0))


def test_question_core_required_exactly_for_open_questions() -> None:
    with pytest.raises(ValidationError):
        core(kind=Kind.OPEN_QUESTION)
    with pytest.raises(ValidationError):
        core(question=QuestionCore(asked_by="p1", asked_at=T0, origin_link="slack://t/1"))
    core(kind=Kind.OPEN_QUESTION, question=QuestionCore(asked_by="p1", asked_at=T0, origin_link="slack://t/1"))


def test_json_schema_names_every_signed_field() -> None:
    schema = item_json_schema()
    assert schema["title"] == "SignedCore"
    assert set(schema["required"]) >= {"id", "schema_version", "kind", "claim", "topics", "scope", "author", "valid_from", "valid_from_explicit", "sources", "extraction_confidence"}
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest core/tests/test_schema.py -v`
Expected: FAIL at collection with `ModuleNotFoundError: No module named 'hivewise_core.schema'`.

- [ ] **Step 3: Write the errors module and the schema**

`core/hivewise_core/errors.py`:

```python
"""Exception hierarchy shared by every Hivewise package."""


class HivewiseError(Exception):
    """Base class for every Hivewise error."""


class StoreError(HivewiseError):
    """A store operation could not be completed."""


class NotFound(StoreError):
    """The id does not exist, or the reader may not see it."""


class IdConflict(StoreError):
    """An insert named an id whose row has different signed fields."""


class CandidateError(StoreError):
    """A candidate operation was applied to a non-candidate, or vice versa."""


class EmbedderMismatch(StoreError):
    """The embedder's model id or dimension differs from the store's KBMeta."""


class ConfigError(HivewiseError):
    """kb.toml is missing, malformed, or names an unknown provider."""
```

`core/hivewise_core/schema.py`:

```python
"""The Hivewise item schema: signed core, managed fields, and the hashing rules."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

import rfc8785
from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator
from ulid import ULID

SCHEMA_VERSION = 1
EXCERPT_MAX = 280
_TRAILING_PUNCTUATION = ".!?;:,"
_WHITESPACE = re.compile(r"\s+")


class Kind(StrEnum):
    FACT = "fact"
    DECISION = "decision"
    HOW_TO = "how-to"
    PREFERENCE = "preference"
    OPEN_QUESTION = "open_question"


class Status(StrEnum):
    CANDIDATE = "candidate"
    EXPIRED = "expired"
    REMOVED = "removed"
    ACTIVE = "active"
    CONTESTED = "contested"
    DISPUTED = "disputed"
    SUPERSEDED = "superseded"
    RETRACTED = "retracted"
    HELD = "held"
    ANSWERED = "answered"


LIVE_STATUSES: frozenset[Status] = frozenset({Status.ACTIVE, Status.CONTESTED, Status.DISPUTED})
SERVABLE_STATUSES: frozenset[Status] = LIVE_STATUSES


class LinkType(StrEnum):
    SUPERSEDES = "supersedes"
    REFINES = "refines"
    DISPUTES = "disputes"
    ANSWERS = "answers"
    DUPLICATE_OF = "duplicate_of"
    RELATED = "related"


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetimes must be timezone-aware")
    return value


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Scope(_Model):
    kind: Literal["person", "team", "org"]
    id: str = Field(min_length=1)

    def __str__(self) -> str:
        return f"{self.kind}:{self.id}"

    @classmethod
    def parse(cls, text: str) -> Scope:
        kind, sep, ident = text.partition(":")
        if not sep or kind not in ("person", "team", "org"):
            raise ValueError(f"not a scope: {text!r}")
        return cls(kind=kind, id=ident)  # type: ignore[arg-type]


class Author(_Model):
    person_id: str | None
    display_name: str = Field(min_length=1)
    harvester_id: str = Field(min_length=1)


class Source(_Model):
    type: str = Field(min_length=1)
    link: str = Field(min_length=1)
    excerpt: str | None = Field(default=None, max_length=EXCERPT_MAX)
    captured_at: datetime

    _aware = field_validator("captured_at")(_require_aware)


class Approval(_Model):
    approver: str = Field(min_length=1)
    approved_at: datetime

    _aware = field_validator("approved_at")(_require_aware)


class QuestionCore(_Model):
    asked_by: str = Field(min_length=1)
    asked_at: datetime
    origin_link: str = Field(min_length=1)

    _aware = field_validator("asked_at")(_require_aware)


class SignedCore(_Model):
    """The fields a harvester signs. Immutable after approval."""

    id: str = Field(min_length=26, max_length=26)
    schema_version: int = SCHEMA_VERSION
    kind: Kind
    claim: str = Field(min_length=1)
    topics: list[str] = Field(default_factory=list)
    project: str | None = None
    scope: Scope
    author: Author
    valid_from: datetime
    valid_from_explicit: bool
    sources: list[Source] = Field(min_length=1)
    extraction_confidence: float = Field(ge=0.0, le=1.0)
    approval: Approval | None = None
    question: QuestionCore | None = None

    _aware = field_validator("valid_from")(_require_aware)

    @model_validator(mode="after")
    def _question_matches_kind(self) -> SignedCore:
        if (self.kind == Kind.OPEN_QUESTION) != (self.question is not None):
            raise ValueError("question is required exactly when kind is open_question")
        return self


class Link(_Model):
    type: LinkType
    to_id: str = Field(min_length=26, max_length=26)


class MergedSource(_Model):
    entry_id: str
    item_id: str
    author: Author
    content_hash: str
    signer_key_id: str | None
    ingested_at: datetime
    source: Source

    _aware = field_validator("ingested_at")(_require_aware)


class Corroboration(_Model):
    entry_id: str
    person_id: str
    signer_key_id: str | None
    ingested_at: datetime

    _aware = field_validator("ingested_at")(_require_aware)


class QuestionState(_Model):
    assigned_expert: str | None = None
    escalations: list[datetime] = Field(default_factory=list)
    proposed_answers: list[str] = Field(default_factory=list)
    answered_by: str | None = None
    closed_at: datetime | None = None


class Item(BaseModel):
    """A signed core plus the server-managed fields."""

    model_config = ConfigDict(extra="forbid")

    core: SignedCore
    signature: str | None = None
    signer_key_id: str | None = None
    status: Status
    valid_to: datetime | None = None
    links: list[Link] = Field(default_factory=list)
    merged_sources: list[MergedSource] = Field(default_factory=list)
    corroborated_by: list[Corroboration] = Field(default_factory=list)
    trust: float = Field(default=0.5, ge=0.0, le=1.0)
    flags: list[str] = Field(default_factory=list)
    ingested_at: datetime | None = None
    question_state: QuestionState | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def content_hash(self) -> str:
        return content_hash(self.core.claim, self.core.scope)

    @field_validator("valid_to", "ingested_at")
    @classmethod
    def _aware_optional(cls, value: datetime | None) -> datetime | None:
        return None if value is None else _require_aware(value)

    @model_validator(mode="after")
    def _consistent(self) -> Item:
        if self.valid_to is not None and self.valid_to < self.core.valid_from:
            raise ValueError("valid_to must not precede valid_from")
        for link in self.links:
            if link.to_id == self.core.id:
                raise ValueError("an item cannot link to itself")
        return self


def normalise_claim(claim: str) -> str:
    text = unicodedata.normalize("NFKC", claim).casefold()
    text = _WHITESPACE.sub(" ", text).strip()
    return text.rstrip(_TRAILING_PUNCTUATION).rstrip()


def content_hash(claim: str, scope: Scope) -> str:
    payload = f"{normalise_claim(claim)}\n{scope}".encode()
    return hashlib.sha256(payload).hexdigest()


def canonical_signed_json(core: SignedCore) -> bytes:
    data: bytes = rfc8785.dumps(core.model_dump(mode="json"))
    return data


def new_item_id() -> str:
    return str(ULID())


def item_json_schema() -> dict[str, Any]:
    return SignedCore.model_json_schema()
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest core/tests/test_schema.py -v && uv run mypy && uv run ruff check core`
Expected: all tests PASS; mypy and ruff clean. If `rfc8785.dumps` rejects a value, the cause is a non-JSON type leaking from `model_dump(mode="json")`; every field above serialises to JSON scalars, lists and objects.

- [ ] **Step 5: Commit**

```bash
git add core/hivewise_core/schema.py core/hivewise_core/errors.py core/tests/test_schema.py
git commit -m "feat(core): item schema with signed core, managed fields and hashing

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 3: Supporting records, store interface, ranking and the fake embedder

**Files:**
- Create: `core/hivewise_core/records.py`, `core/hivewise_core/store.py`, `core/hivewise_core/ranking.py`, `core/hivewise_core/models.py`, `core/hivewise_core/testing/__init__.py`, `core/hivewise_core/testing/factories.py`, `core/tests/test_records.py`, `core/tests/test_ranking.py`, `core/tests/test_models.py`

**Interfaces:**
- Consumes: `hivewise_core.schema` from Task 2.
- Produces, in `hivewise_core.records`:
  - `class AuditEvent(BaseModel)`: `time: datetime`, `actor: str`, `on_behalf_of: str | None`, `action: str`, `item_id: str | None`
  - `class TombstoneKind(StrEnum)`: `FORGET = "forget"`, `RETRACTION = "retraction"`
  - `class Tombstone(BaseModel)`: `item_id: str`, `keyed_hash: str`, `kind: TombstoneKind`, `time: datetime`
  - `class ConnectorState(BaseModel)`: `connector: str`, `scope: str`, `cursor: str`, `updated_at: datetime`
  - `class KBMeta(BaseModel)`: `embedding_model: str`, `embedding_dimension: int`, `schema_version: int`, `secret: str`
  - `author_keys(author: Author) -> list[str]`: `["person:<id>", "name:<normalised display name>"]` when linked, `["name:<normalised display name>"]` otherwise
  - `keyed_hash(secret: str, content_hash: str, author_key: str | None) -> str`: HMAC-SHA256 hex; `author_key=None` is the author-free `--everyone` form
- In `hivewise_core.store`:
  - `class Reader(BaseModel)`: `person_id: str`, `scopes: frozenset[str] | None` (None means unrestricted and is used only by solo mode); `can_read(scope: Scope | str) -> bool`
  - `class SearchQuery(BaseModel)`: `text: str | None`, `vector: list[float] | None`, `scopes: set[str] | None`, `statuses: set[Status] | None`, `kinds: set[Kind] | None`, `project: str | None`, `topics: set[str] | None`, `valid_from: datetime | None`, `valid_to: datetime | None`, `ingested_from: datetime | None`, `ingested_to: datetime | None`, `as_of: datetime | None`, `k: int = 10`
  - `class SearchHit(BaseModel)`: `item: Item`, `score: float`, `keyword_rank: int | None`, `vector_rank: int | None`
  - `class HistoryEntry(BaseModel)`: `time: datetime`, `kind: Literal["supersedes", "superseded_by", "audit"]`, `item_id: str`, `action: str | None`
  - `class InsertOutcome(StrEnum)`: `CREATED, PROMOTED, NOOP, REJECTED`; `class InsertResult(BaseModel)`: `id: str`, `outcome: InsertOutcome`, `reason: str | None`
  - `class ErasureReport(BaseModel)`: `item_id: str`, `removed: bool`, `tombstones: int`, `unlinked: int`, `restored: list[str]`, `co_contributors: list[str]`
  - `class Capabilities(BaseModel)`: `vector_search: bool`, `row_level_security: bool`, `history_rewrite: bool`
  - `Clock = Callable[[], datetime]`
  - `class Store(Protocol)` with the method signatures listed in Step 3. Every adapter in M1 implements all of them.
- In `hivewise_core.ranking`: `reciprocal_rank_fusion(rankings: Sequence[Sequence[str]], k: int = 60) -> dict[str, float]`; `boost(score: float, *, trust: float, ingested_at: datetime | None, now: datetime, recency_days: int = 30) -> float`; `cosine(a: Sequence[float], b: Sequence[float]) -> float`
- In `hivewise_core.models`: `class Embedder(Protocol)`: `model_id: str`, `dimension: int`, `embed(texts: Sequence[str]) -> list[list[float]]`; `class FakeEmbedder` with `__init__(self, dimension: int = 64)` and `model_id = "fake-hash-v1"`
- In `hivewise_core.testing.factories`: `T0: datetime`, `make_core(**overrides) -> SignedCore`, `make_item(status: Status = Status.ACTIVE, **core_overrides) -> Item`, `class FakeClock` with `now`, `__call__()` and `tick(**timedelta_kwargs)`, readers `PLATFORM = Reader(person_id="p1", scopes=frozenset({"person:p1", "team:platform", "org:acme"}))`, `FINANCE = Reader(person_id="p2", scopes=frozenset({"person:p2", "team:finance", "org:acme"}))`, `SOLO = Reader(person_id="solo", scopes=None)`

- [ ] **Step 1: Write the failing tests**

`core/tests/test_records.py`:

```python
from datetime import UTC, datetime

from hivewise_core.records import AuditEvent, author_keys, keyed_hash
from hivewise_core.schema import Author


def test_author_keys_linked_and_unlinked() -> None:
    linked = Author(person_id="p1", display_name="Alice  Smith", harvester_id="h1")
    unlinked = Author(person_id=None, display_name="Alice Smith.", harvester_id="h2")
    assert author_keys(linked) == ["person:p1", "name:alice smith"]
    assert author_keys(unlinked) == ["name:alice smith"]


def test_keyed_hash_is_secret_and_author_dependent() -> None:
    h = "ab" * 32
    a = keyed_hash("s1", h, "person:p1")
    assert a == keyed_hash("s1", h, "person:p1")
    assert a != keyed_hash("s2", h, "person:p1")
    assert a != keyed_hash("s1", h, "person:p2")
    assert a != keyed_hash("s1", h, None)
    assert len(a) == 64


def test_audit_event_has_no_claim_field() -> None:
    assert "claim" not in AuditEvent.model_fields and "content_hash" not in AuditEvent.model_fields
    AuditEvent(time=datetime(2026, 1, 1, tzinfo=UTC), actor="p1", on_behalf_of=None, action="insert", item_id="x")
```

`core/tests/test_ranking.py`:

```python
from datetime import UTC, datetime, timedelta

import pytest

from hivewise_core.ranking import boost, cosine, reciprocal_rank_fusion


def test_rrf_prefers_items_high_in_both_lists() -> None:
    scores = reciprocal_rank_fusion([["a", "b", "c"], ["b", "a", "d"]])
    assert scores["a"] == pytest.approx(1 / 61 + 1 / 62)
    assert scores["b"] == pytest.approx(1 / 62 + 1 / 61)
    assert scores["c"] == pytest.approx(1 / 63)
    assert scores["d"] == pytest.approx(1 / 63)
    assert set(scores) == {"a", "b", "c", "d"}


def test_rrf_with_one_empty_list_still_ranks_the_other() -> None:
    assert reciprocal_rank_fusion([[], ["x"]]) == {"x": pytest.approx(1 / 61)}


def test_boost_rewards_trust_and_recency() -> None:
    now = datetime(2026, 10, 10, tzinfo=UTC)
    base = 1.0
    assert boost(base, trust=1.0, ingested_at=now, now=now) == pytest.approx(1.1)
    assert boost(base, trust=0.0, ingested_at=now - timedelta(days=31), now=now) == pytest.approx(0.5)
    assert boost(base, trust=0.5, ingested_at=None, now=now) == pytest.approx(0.75)


def test_cosine() -> None:
    assert cosine([1, 0], [1, 0]) == pytest.approx(1.0)
    assert cosine([1, 0], [0, 1]) == pytest.approx(0.0)
    assert cosine([0, 0], [1, 0]) == 0.0
```

`core/tests/test_models.py` (the fake embedder part; Task 8 appends to this file):

```python
import pytest

from hivewise_core.models import Embedder, FakeEmbedder
from hivewise_core.ranking import cosine


def test_fake_embedder_is_deterministic_and_unit_length() -> None:
    e: Embedder = FakeEmbedder(dimension=16)
    [a], [b] = e.embed(["Deploys happen on Tuesday."]), e.embed(["deploys happen on tuesday"])
    assert a == b and len(a) == 16
    assert sum(x * x for x in a) == pytest.approx(1.0)
    assert e.model_id == "fake-hash-v1" and e.dimension == 16


def test_fake_embedder_similarity_tracks_word_overlap() -> None:
    e = FakeEmbedder(dimension=64)
    q, same, near, far = e.embed(
        ["retention is 30 days", "retention is 30 days", "retention is 90 days", "the cat sat on the mat"]
    )
    assert cosine(q, same) > cosine(q, near) > cosine(q, far)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest core/tests/test_records.py core/tests/test_ranking.py core/tests/test_models.py -v`
Expected: FAIL at collection with `ModuleNotFoundError` for `hivewise_core.records`.

- [ ] **Step 3: Write records, store types and the protocol, ranking, the embedder, and factories**

`core/hivewise_core/records.py`:

```python
"""Supporting records that are not items, and the keyed-hash rules."""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from hivewise_core.schema import Author, normalise_claim


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AuditEvent(_Record):
    """Who did what to which item. Never carries claim text or hashes."""

    time: datetime
    actor: str
    on_behalf_of: str | None
    action: str
    item_id: str | None


class TombstoneKind(StrEnum):
    FORGET = "forget"
    RETRACTION = "retraction"


class Tombstone(_Record):
    item_id: str
    keyed_hash: str
    kind: TombstoneKind
    time: datetime


class ConnectorState(_Record):
    connector: str
    scope: str
    cursor: str
    updated_at: datetime


class KBMeta(_Record):
    embedding_model: str
    embedding_dimension: int
    schema_version: int
    secret: str


def author_keys(author: Author) -> list[str]:
    keys: list[str] = []
    if author.person_id is not None:
        keys.append(f"person:{author.person_id}")
    keys.append(f"name:{normalise_claim(author.display_name)}")
    return keys


def keyed_hash(secret: str, content_hash: str, author_key: str | None) -> str:
    message = content_hash if author_key is None else f"{content_hash}|{author_key}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
```

`core/hivewise_core/store.py`:

```python
"""The Store protocol every adapter implements, and its request and result types."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from hivewise_core.records import AuditEvent, ConnectorState, KBMeta, Tombstone, TombstoneKind
from hivewise_core.schema import Item, Kind, LinkType, Scope, SignedCore, Source, Status

Clock = Callable[[], datetime]


class Reader(BaseModel):
    """The principal a read is performed for. scopes=None is unrestricted (solo mode only)."""

    model_config = ConfigDict(frozen=True)

    person_id: str
    scopes: frozenset[str] | None

    def can_read(self, scope: Scope | str) -> bool:
        return self.scopes is None or str(scope) in self.scopes


class SearchQuery(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str | None = None
    vector: list[float] | None = None
    scopes: set[str] | None = None
    statuses: set[Status] | None = None
    kinds: set[Kind] | None = None
    project: str | None = None
    topics: set[str] | None = None
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    ingested_from: datetime | None = None
    ingested_to: datetime | None = None
    as_of: datetime | None = None
    k: int = Field(default=10, ge=1, le=1000)


class SearchHit(BaseModel):
    item: Item
    score: float
    keyword_rank: int | None
    vector_rank: int | None


class HistoryEntry(BaseModel):
    time: datetime
    kind: Literal["supersedes", "superseded_by", "audit"]
    item_id: str
    action: str | None = None


class InsertOutcome(StrEnum):
    CREATED = "created"
    PROMOTED = "promoted"
    NOOP = "noop"
    REJECTED = "rejected"


class InsertResult(BaseModel):
    id: str
    outcome: InsertOutcome
    reason: str | None = None


class ErasureReport(BaseModel):
    item_id: str
    removed: bool
    tombstones: int
    unlinked: int
    restored: list[str]
    co_contributors: list[str]


class Capabilities(BaseModel):
    vector_search: bool
    row_level_security: bool
    history_rewrite: bool


class Store(Protocol):
    """M1 subset of the spec's store interface. M3 extends it with keys, tokens, disputes, votes and questions."""

    # Items and candidates
    def put_candidate(self, item: Item) -> None: ...
    def edit_candidate(self, item_id: str, core: SignedCore) -> Item: ...
    def list_candidates(self, reviewer: str) -> list[Item]: ...
    def discard_candidate(self, item_id: str, *, actor: str) -> None: ...
    def approve(self, item_id: str, approver: str) -> Item: ...
    def insert(self, items: Sequence[Item], *, actor: str) -> list[InsertResult]: ...

    # Server-managed fields
    def merge(
        self,
        target_id: str,
        item_id: str,
        sources: Sequence[Source],
        corroborator: str | None,
        *,
        author: "Author",
        content_hash: str,
        signer_key_id: str | None = None,
        actor: str,
    ) -> list[str]: ...
    def unmerge(self, target_id: str, entry_ids: Sequence[str], *, actor: str) -> None: ...
    def update_state(
        self,
        item_id: str,
        *,
        status: Status | None = None,
        valid_to: datetime | None | Literal["clear"] = None,
        trust: float | None = None,
        flags: Sequence[str] | None = None,
        actor: str,
    ) -> Item: ...
    def link(self, from_id: str, type: LinkType, to_id: str, *, actor: str) -> None: ...
    def unlink(self, from_id: str, type: LinkType, to_id: str, *, actor: str) -> None: ...

    # Reads
    def get(self, item_id: str, reader: Reader) -> Item | None: ...
    def search(self, query: SearchQuery, reader: Reader) -> list[SearchHit]: ...
    def neighbours(self, item: Item, k: int, scopes: Sequence[str]) -> list[SearchHit]: ...
    def history(self, item_id: str, reader: Reader) -> list[HistoryEntry]: ...

    # Erasure
    def forget(self, item_id: str, *, actor: str, everyone: bool = False) -> ErasureReport: ...

    # Supporting records
    def get_cursor(self, connector: str, scope: str) -> ConnectorState | None: ...
    def set_cursor(self, connector: str, scope: str, cursor: str) -> ConnectorState: ...
    def append_audit(self, event: AuditEvent) -> None: ...
    def query_audit(self, *, item_id: str | None = None, since: datetime | None = None) -> list[AuditEvent]: ...
    def put_tombstone(self, item_id: str, keyed_hash: str, kind: TombstoneKind) -> Tombstone: ...
    def has_tombstone(self, keyed_hash: str) -> Tombstone | None: ...
    def tombstones_since(self, since: datetime) -> list[Tombstone]: ...
    def get_meta(self) -> KBMeta: ...

    @property
    def capabilities(self) -> Capabilities: ...
```

Add `from hivewise_core.schema import Author` to the import line so the string annotation on `merge` can be a plain `Author`; the quotes above are only to keep the snippet readable. Final import line: `from hivewise_core.schema import Author, Item, Kind, LinkType, Scope, SignedCore, Source, Status`.

`core/hivewise_core/ranking.py`:

```python
"""Fusion and boosting shared by every adapter, so ranking is adapter-independent."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta


def reciprocal_rank_fusion(rankings: Sequence[Sequence[str]], k: int = 60) -> dict[str, float]:
    scores: dict[str, float] = {}
    for ranking in rankings:
        for position, item_id in enumerate(ranking, start=1):
            scores[item_id] = scores.get(item_id, 0.0) + 1.0 / (k + position)
    return scores


def boost(
    score: float,
    *,
    trust: float,
    ingested_at: datetime | None,
    now: datetime,
    recency_days: int = 30,
) -> float:
    recent = ingested_at is not None and now - ingested_at <= timedelta(days=recency_days)
    return score * (0.5 + 0.5 * trust) * (1.1 if recent else 1.0)


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)
```

`core/hivewise_core/models.py` (Task 8 extends this file):

```python
"""Model layer: role-based protocols and providers."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from typing import Protocol

from hivewise_core.schema import normalise_claim


class Embedder(Protocol):
    model_id: str
    dimension: int

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class FakeEmbedder:
    """Deterministic hashed bag-of-words embedding. Offline, dependency-free, test-only."""

    model_id = "fake-hash-v1"

    def __init__(self, dimension: int = 64) -> None:
        self.dimension = dimension

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            vector = [0.0] * self.dimension
            for token in normalise_claim(text).split():
                bucket = int(hashlib.sha256(token.encode()).hexdigest(), 16) % self.dimension
                vector[bucket] += 1.0
            norm = math.sqrt(sum(x * x for x in vector)) or 1.0
            vectors.append([x / norm for x in vector])
        return vectors
```

`core/hivewise_core/testing/__init__.py`: `"""Test helpers and the adapter contract suite."""`

`core/hivewise_core/testing/factories.py`:

```python
"""Factories and fixtures shared by the contract suite and package tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from hivewise_core.schema import (
    SCHEMA_VERSION,
    Approval,
    Author,
    Item,
    Kind,
    Scope,
    SignedCore,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.store import Reader

T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)

PLATFORM = Reader(person_id="p1", scopes=frozenset({"person:p1", "team:platform", "org:acme"}))
FINANCE = Reader(person_id="p2", scopes=frozenset({"person:p2", "team:finance", "org:acme"}))
SOLO = Reader(person_id="solo", scopes=None)

ALICE = Author(person_id="p1", display_name="Alice", harvester_id="h1")
BOB = Author(person_id="p2", display_name="Bob", harvester_id="h2")


class FakeClock:
    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def tick(self, **kwargs: int) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


def make_core(**overrides: Any) -> SignedCore:
    base: dict[str, Any] = dict(
        id=new_item_id(),
        schema_version=SCHEMA_VERSION,
        kind=Kind.FACT,
        claim="Deploys happen on Tuesday.",
        topics=["deploys"],
        project=None,
        scope=Scope(kind="team", id="platform"),
        author=ALICE,
        valid_from=T0,
        valid_from_explicit=False,
        sources=[Source(type="session", link="session://1", excerpt="deploys on tuesday", captured_at=T0)],
        extraction_confidence=0.9,
        approval=Approval(approver="p1", approved_at=T0),
        question=None,
    )
    base.update(overrides)
    return SignedCore(**base)


def make_item(status: Status = Status.ACTIVE, **core_overrides: Any) -> Item:
    if status == Status.CANDIDATE and "approval" not in core_overrides:
        core_overrides["approval"] = None
    return Item(core=make_core(**core_overrides), status=status)
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest core/tests/test_records.py core/tests/test_ranking.py core/tests/test_models.py -v && uv run mypy && uv run ruff check core`
Expected: all PASS, mypy and ruff clean.

- [ ] **Step 5: Commit**

```bash
git add core/hivewise_core core/tests
git commit -m "feat(core): supporting records, Store protocol, ranking and fake embedder

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 4: Contract suite, part 1, and the in-memory reference adapter

The contract suite is the specification of every adapter, written as tests. This task covers candidates, approval, insert idempotency, `get`, scope isolation and status defaults. Tasks 5 to 7 extend the same suite class and the same memory store.

**Files:**
- Create: `core/hivewise_core/testing/contract.py`, `core/hivewise_core/memory_store.py`, `core/tests/test_memory_store.py`

**Interfaces:**
- Consumes: Task 2 schema, Task 3 store types, factories and `FakeEmbedder`.
- Produces:
  - `class StoreContract` in `hivewise_core.testing.contract`. Subclasses provide a `store` fixture that returns a fresh, empty `Store` built with the `embedder` and `clock` fixtures the base class defines. Every `test_*` method on the class runs against the subclass's store.
  - `class MemoryStore(Store)` in `hivewise_core.memory_store`, constructed as `MemoryStore(embedder: Embedder, *, clock: Clock | None = None)`.
  - Behavioural rules every adapter inherits from these tests: `put_candidate` requires status `candidate` and `approval is None`; `approve` sets `core.approval = Approval(approver, clock())` in place; `insert` of a status-`candidate` item raises `CandidateError`; `insert` stamps `ingested_at = clock()` on created and promoted rows; `get` returns any status to a reader who can read the scope and `None` otherwise; `search` with `statuses=None` returns only `SERVABLE_STATUSES`.

- [ ] **Step 1: Write the contract tests and the memory-store test module**

`core/hivewise_core/testing/contract.py`:

```python
"""The adapter contract. Subclass, provide a `store` fixture, and every test runs against it."""

from __future__ import annotations

import pytest

from hivewise_core.errors import CandidateError, NotFound
from hivewise_core.models import FakeEmbedder
from hivewise_core.schema import Approval, Status
from hivewise_core.store import InsertOutcome, SearchQuery, Store
from hivewise_core.testing.factories import FINANCE, PLATFORM, SOLO, FakeClock, make_item


class StoreContract:
    @pytest.fixture
    def embedder(self) -> FakeEmbedder:
        return FakeEmbedder(dimension=64)

    @pytest.fixture
    def clock(self) -> FakeClock:
        return FakeClock()

    @pytest.fixture
    def store(self, embedder: FakeEmbedder, clock: FakeClock) -> Store:  # pragma: no cover - overridden
        raise NotImplementedError("adapter test module must override the store fixture")

    # --- candidates and approval -------------------------------------------------

    def test_candidate_round_trip_edit_and_approve(self, store: Store, clock: FakeClock) -> None:
        cand = make_item(Status.CANDIDATE)
        store.put_candidate(cand)
        assert [c.core.id for c in store.list_candidates("p1")] == [cand.core.id]
        edited = store.edit_candidate(cand.core.id, cand.core.model_copy(update={"claim": "Deploys happen on Wednesday."}))
        assert edited.core.claim == "Deploys happen on Wednesday."
        assert edited.core.id == cand.core.id
        clock.tick(minutes=5)
        approved = store.approve(cand.core.id, "p1")
        assert approved.core.approval == Approval(approver="p1", approved_at=clock.now)
        assert approved.status == Status.CANDIDATE
        assert store.get(cand.core.id, PLATFORM) is not None

    def test_put_candidate_rejects_non_candidates_and_approved_cores(self, store: Store) -> None:
        with pytest.raises(CandidateError):
            store.put_candidate(make_item(Status.ACTIVE))
        with pytest.raises(CandidateError):
            store.put_candidate(make_item(Status.CANDIDATE, approval=Approval(approver="p1", approved_at=make_item().core.valid_from)))

    def test_edit_after_approve_is_refused(self, store: Store) -> None:
        cand = make_item(Status.CANDIDATE)
        store.put_candidate(cand)
        store.approve(cand.core.id, "p1")
        with pytest.raises(CandidateError):
            store.edit_candidate(cand.core.id, cand.core.model_copy(update={"claim": "changed"}))

    def test_discard_candidate_removes_it_and_audits(self, store: Store) -> None:
        cand = make_item(Status.CANDIDATE)
        store.put_candidate(cand)
        store.discard_candidate(cand.core.id, actor="p1")
        assert store.list_candidates("p1") == []
        assert store.get(cand.core.id, SOLO) is None
        assert [e.action for e in store.query_audit(item_id=cand.core.id)] == ["discard_candidate"]
        with pytest.raises(NotFound):
            store.discard_candidate(cand.core.id, actor="p1")

    def test_candidates_are_not_searchable(self, store: Store) -> None:
        cand = make_item(Status.CANDIDATE)
        store.put_candidate(cand)
        assert store.search(SearchQuery(text="deploys"), SOLO) == []

    # --- insert ------------------------------------------------------------------

    def test_insert_creates_and_stamps_ingested_at(self, store: Store, clock: FakeClock) -> None:
        item = make_item()
        [result] = store.insert([item], actor="ingest")
        assert result.outcome == InsertOutcome.CREATED
        stored = store.get(item.core.id, PLATFORM)
        assert stored is not None and stored.ingested_at == clock.now and stored.status == Status.ACTIVE

    def test_insert_promotes_an_approved_candidate_in_place(self, store: Store, clock: FakeClock) -> None:
        cand = make_item(Status.CANDIDATE)
        store.put_candidate(cand)
        approved = store.approve(cand.core.id, "p1")
        clock.tick(hours=1)
        [result] = store.insert([approved.model_copy(update={"status": Status.ACTIVE})], actor="ingest")
        assert result.outcome == InsertOutcome.PROMOTED
        stored = store.get(cand.core.id, PLATFORM)
        assert stored is not None and stored.status == Status.ACTIVE and stored.ingested_at == clock.now
        assert store.list_candidates("p1") == []

    def test_insert_resend_is_noop_and_changed_core_is_rejected(self, store: Store, clock: FakeClock) -> None:
        item = make_item()
        store.insert([item], actor="ingest")
        first = store.get(item.core.id, PLATFORM)
        clock.tick(days=1)
        [again] = store.insert([item], actor="ingest")
        assert again.outcome == InsertOutcome.NOOP
        changed = item.model_copy(update={"core": item.core.model_copy(update={"claim": "Deploys happen on Friday."})})
        [rejected] = store.insert([changed], actor="ingest")
        assert rejected.outcome == InsertOutcome.REJECTED and rejected.reason == "id_conflict"
        assert store.get(item.core.id, PLATFORM) == first

    def test_insert_refuses_candidate_status(self, store: Store) -> None:
        with pytest.raises(CandidateError):
            store.insert([make_item(Status.CANDIDATE)], actor="ingest")

    def test_insert_batch_is_atomic_for_writes(self, store: Store) -> None:
        a, b = make_item(), make_item(claim="Retention is 30 days.")
        results = store.insert([a, b], actor="ingest")
        assert [r.outcome for r in results] == [InsertOutcome.CREATED, InsertOutcome.CREATED]
        assert [e.action for e in store.query_audit(item_id=a.core.id)] == ["insert"]

    # --- get and scope isolation --------------------------------------------------

    def test_get_respects_reader_scopes(self, store: Store) -> None:
        item = make_item()
        store.insert([item], actor="ingest")
        assert store.get(item.core.id, PLATFORM) is not None
        assert store.get(item.core.id, FINANCE) is None
        assert store.get(item.core.id, SOLO) is not None

    def test_get_unknown_id_is_none(self, store: Store) -> None:
        assert store.get("01ARZ3NDEKTSV4RRFFQ69G5FAV", SOLO) is None

    def test_search_respects_reader_scopes_even_on_exact_match(self, store: Store) -> None:
        item = make_item()
        store.insert([item], actor="ingest")
        assert [h.item.core.id for h in store.search(SearchQuery(text=item.core.claim), PLATFORM)] == [item.core.id]
        assert store.search(SearchQuery(text=item.core.claim), FINANCE) == []

    def test_search_default_statuses_are_servable_only(self, store: Store) -> None:
        shown = [make_item(Status.ACTIVE), make_item(Status.CONTESTED), make_item(Status.DISPUTED)]
        hidden = [make_item(s) for s in (Status.SUPERSEDED, Status.RETRACTED, Status.HELD, Status.EXPIRED)]
        store.insert(shown + hidden, actor="ingest")
        ids = {h.item.core.id for h in store.search(SearchQuery(text="deploys", k=50), SOLO)}
        assert ids == {i.core.id for i in shown}
        explicit = store.search(SearchQuery(text="deploys", statuses={Status.RETRACTED}, k=50), SOLO)
        assert {h.item.core.id for h in explicit} == {hidden[1].core.id}
```

`core/tests/test_memory_store.py`:

```python
import pytest

from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.testing.contract import StoreContract
from hivewise_core.testing.factories import FakeClock


class TestMemoryStore(StoreContract):
    @pytest.fixture
    def store(self, embedder: FakeEmbedder, clock: FakeClock) -> MemoryStore:
        return MemoryStore(embedder, clock=clock)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest core/tests/test_memory_store.py -v`
Expected: FAIL at collection with `ModuleNotFoundError: No module named 'hivewise_core.memory_store'`.

- [ ] **Step 3: Write the memory store**

`core/hivewise_core/memory_store.py`. Methods for Tasks 5 to 7 are added later; the `_rows`, `_audit`, `_tombstones`, `_cursors` and `_meta` attributes are all declared now so later tasks only add methods.

```python
"""Reference in-memory Store. The contract suite is developed against this adapter."""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from hivewise_core.errors import CandidateError, NotFound
from hivewise_core.models import Embedder
from hivewise_core.ranking import boost, cosine, reciprocal_rank_fusion
from hivewise_core.records import AuditEvent, ConnectorState, KBMeta, Tombstone, TombstoneKind
from hivewise_core.schema import (
    SCHEMA_VERSION,
    SERVABLE_STATUSES,
    Approval,
    Author,
    Item,
    LinkType,
    SignedCore,
    Source,
    Status,
    canonical_signed_json,
    normalise_claim,
)
from hivewise_core.store import (
    Capabilities,
    Clock,
    ErasureReport,
    HistoryEntry,
    InsertOutcome,
    InsertResult,
    Reader,
    SearchHit,
    SearchQuery,
)


@dataclass
class _Row:
    item: Item
    vector: list[float]


class MemoryStore:
    def __init__(self, embedder: Embedder, *, clock: Clock | None = None) -> None:
        self._embedder = embedder
        self._clock: Clock = clock or (lambda: datetime.now(UTC))
        self._rows: dict[str, _Row] = {}
        self._audit: list[AuditEvent] = []
        self._tombstones: dict[str, Tombstone] = {}
        self._cursors: dict[tuple[str, str], ConnectorState] = {}
        self._meta = KBMeta(
            embedding_model=embedder.model_id,
            embedding_dimension=embedder.dimension,
            schema_version=SCHEMA_VERSION,
            secret=secrets.token_hex(32),
        )

    # --- helpers -------------------------------------------------------------------

    def _embed(self, item: Item) -> list[float]:
        return self._embedder.embed([item.core.claim])[0]

    def _audit_write(self, actor: str, action: str, item_id: str | None) -> None:
        self._audit.append(AuditEvent(time=self._clock(), actor=actor, on_behalf_of=None, action=action, item_id=item_id))

    def _row(self, item_id: str) -> _Row:
        try:
            return self._rows[item_id]
        except KeyError as exc:
            raise NotFound(item_id) from exc

    # --- candidates ----------------------------------------------------------------

    def put_candidate(self, item: Item) -> None:
        if item.status != Status.CANDIDATE or item.core.approval is not None:
            raise CandidateError("put_candidate takes an unapproved item with status candidate")
        if item.core.id in self._rows:
            raise CandidateError(f"{item.core.id} already exists")
        self._rows[item.core.id] = _Row(item=item, vector=self._embed(item))
        self._audit_write(item.core.author.person_id or item.core.author.harvester_id, "put_candidate", item.core.id)

    def edit_candidate(self, item_id: str, core: SignedCore) -> Item:
        row = self._row(item_id)
        if row.item.status != Status.CANDIDATE or row.item.core.approval is not None:
            raise CandidateError("only unapproved candidates can be edited")
        if core.id != item_id:
            raise CandidateError("edit_candidate cannot change the id")
        row.item = row.item.model_copy(update={"core": core})
        row.vector = self._embed(row.item)
        self._audit_write(core.author.person_id or core.author.harvester_id, "edit_candidate", item_id)
        return row.item

    def list_candidates(self, reviewer: str) -> list[Item]:
        return [
            r.item
            for r in self._rows.values()
            if r.item.status == Status.CANDIDATE and r.item.core.author.person_id == reviewer
        ]

    def discard_candidate(self, item_id: str, *, actor: str) -> None:
        row = self._row(item_id)
        if row.item.status != Status.CANDIDATE:
            raise CandidateError("discard_candidate takes a candidate")
        del self._rows[item_id]
        self._audit_write(actor, "discard_candidate", item_id)

    def approve(self, item_id: str, approver: str) -> Item:
        row = self._row(item_id)
        if row.item.status != Status.CANDIDATE or row.item.core.approval is not None:
            raise CandidateError("approve takes an unapproved candidate")
        core = row.item.core.model_copy(update={"approval": Approval(approver=approver, approved_at=self._clock())})
        row.item = row.item.model_copy(update={"core": core})
        self._audit_write(approver, "approve", item_id)
        return row.item

    # --- insert --------------------------------------------------------------------

    def insert(self, items: Sequence[Item], *, actor: str) -> list[InsertResult]:
        for item in items:
            if item.status == Status.CANDIDATE:
                raise CandidateError("insert takes items whose status ingest already decided")
        staged: list[tuple[Item, InsertOutcome]] = []
        results: list[InsertResult] = []
        for item in items:
            existing = self._rows.get(item.core.id)
            if existing is None:
                staged.append((item, InsertOutcome.CREATED))
                results.append(InsertResult(id=item.core.id, outcome=InsertOutcome.CREATED))
                continue
            same = canonical_signed_json(existing.item.core) == canonical_signed_json(item.core)
            if existing.item.status == Status.CANDIDATE and same:
                staged.append((item, InsertOutcome.PROMOTED))
                results.append(InsertResult(id=item.core.id, outcome=InsertOutcome.PROMOTED))
            elif same:
                results.append(InsertResult(id=item.core.id, outcome=InsertOutcome.NOOP))
            else:
                results.append(InsertResult(id=item.core.id, outcome=InsertOutcome.REJECTED, reason="id_conflict"))
                self._audit_write(actor, "reject_id_conflict", item.core.id)
        now = self._clock()
        for item, _outcome in staged:
            written = item.model_copy(update={"ingested_at": now})
            self._rows[item.core.id] = _Row(item=written, vector=self._embed(written))
            self._audit_write(actor, "insert", item.core.id)
        return results

    # --- reads ---------------------------------------------------------------------

    def get(self, item_id: str, reader: Reader) -> Item | None:
        row = self._rows.get(item_id)
        if row is None or not reader.can_read(row.item.core.scope):
            return None
        return self._visible(row.item, reader)

    def _visible(self, item: Item, reader: Reader) -> Item:
        links = [
            link
            for link in item.links
            if link.to_id in self._rows and reader.can_read(self._rows[link.to_id].item.core.scope)
        ]
        return item if links == item.links else item.model_copy(update={"links": links})

    def _candidates_for_search(self, query: SearchQuery, reader: Reader) -> list[_Row]:
        statuses = query.statuses
        if statuses is None:
            statuses = set(SERVABLE_STATUSES) | ({Status.SUPERSEDED} if query.as_of else set())
        rows: list[_Row] = []
        for row in self._rows.values():
            item = row.item
            if item.status not in statuses or not reader.can_read(item.core.scope):
                continue
            if query.scopes is not None and str(item.core.scope) not in query.scopes:
                continue
            if query.kinds is not None and item.core.kind not in query.kinds:
                continue
            if query.project is not None and item.core.project != query.project:
                continue
            if query.topics is not None and not (set(item.core.topics) & query.topics):
                continue
            if query.valid_from is not None and item.core.valid_from < query.valid_from:
                continue
            if query.valid_to is not None and item.core.valid_from > query.valid_to:
                continue
            if query.ingested_from is not None and (item.ingested_at is None or item.ingested_at < query.ingested_from):
                continue
            if query.ingested_to is not None and (item.ingested_at is None or item.ingested_at > query.ingested_to):
                continue
            if query.as_of is not None:
                if item.core.valid_from > query.as_of:
                    continue
                if item.valid_to is not None and item.valid_to <= query.as_of:
                    continue
            rows.append(row)
        return rows

    def search(self, query: SearchQuery, reader: Reader) -> list[SearchHit]:
        rows = self._candidates_for_search(query, reader)
        return self._rank(rows, query.text, query.vector, query.k, reader)

    def _rank(
        self, rows: list[_Row], text: str | None, vector: list[float] | None, k: int, reader: Reader
    ) -> list[SearchHit]:
        if text is None and vector is None:
            ordered = sorted(rows, key=lambda r: (r.item.ingested_at or datetime.min.replace(tzinfo=UTC)), reverse=True)
            return [SearchHit(item=self._visible(r.item, reader), score=0.0, keyword_rank=None, vector_rank=None) for r in ordered[:k]]
        keyword: list[str] = []
        if text is not None:
            tokens = set(normalise_claim(text).split())
            scored = []
            for row in rows:
                words = set(normalise_claim(row.item.core.claim).split()) | {normalise_claim(t) for t in row.item.core.topics}
                overlap = len(tokens & words)
                if overlap:
                    scored.append((overlap / max(len(words), 1), overlap, row.item.core.id))
            keyword = [i for _, _, i in sorted(scored, reverse=True)]
        vec: list[str] = []
        if text is not None or vector is not None:
            q = vector if vector is not None else self._embedder.embed([text or ""])[0]
            sims = sorted(((cosine(q, r.vector), r.item.core.id) for r in rows), reverse=True)
            vec = [i for s, i in sims if s > 0.0]
        fused = reciprocal_rank_fusion([keyword, vec])
        now = self._clock()
        hits: list[SearchHit] = []
        for item_id, score in fused.items():
            item = self._rows[item_id].item
            hits.append(
                SearchHit(
                    item=self._visible(item, reader),
                    score=boost(score, trust=item.trust, ingested_at=item.ingested_at, now=now),
                    keyword_rank=keyword.index(item_id) + 1 if item_id in keyword else None,
                    vector_rank=vec.index(item_id) + 1 if item_id in vec else None,
                )
            )
        hits.sort(key=lambda h: (-h.score, h.item.core.id))
        return hits[:k]

    # --- supporting records (Task 7 adds the rest) -----------------------------------

    def append_audit(self, event: AuditEvent) -> None:
        self._audit.append(event)

    def query_audit(self, *, item_id: str | None = None, since: datetime | None = None) -> list[AuditEvent]:
        return [
            e
            for e in self._audit
            if (item_id is None or e.item_id == item_id) and (since is None or e.time >= since)
        ]

    def get_meta(self) -> KBMeta:
        return self._meta

    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(vector_search=True, row_level_security=False, history_rewrite=False)
```

Unused imports (`Author`, `LinkType`, `Source`, `ErasureReport`, `HistoryEntry`, `Literal`, `Tombstone`, `TombstoneKind`, `ConnectorState`) are used by Tasks 5 to 7. To keep ruff green now, add `# noqa: F401` to the two import lines that carry them, and remove the noqa in Task 7.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest core/tests/test_memory_store.py -v && uv run mypy && uv run ruff check core`
Expected: 14 PASS. mypy may complain that `MemoryStore` does not satisfy `Store` where the subclass fixture is typed; that is expected until Task 7 completes the protocol, and the fixture above is typed as `MemoryStore`, not `Store`, for that reason.

- [ ] **Step 5: Commit**

```bash
git add core/hivewise_core/testing/contract.py core/hivewise_core/memory_store.py core/tests/test_memory_store.py
git commit -m "feat(core): contract suite part 1 and in-memory reference store

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 5: Contract suite, part 2: links, state updates, history and supersede chains

**Files:**
- Modify: `core/hivewise_core/schema.py` (add `Item.replace`), `core/hivewise_core/testing/contract.py` (append tests), `core/hivewise_core/memory_store.py` (append methods)

**Interfaces:**
- Consumes: Task 4's `StoreContract` and `MemoryStore`.
- Produces:
  - `Item.replace(**update: Any) -> Item`: returns a revalidated copy; raises `StoreError` wrapping `ValidationError` when the update breaks an invariant (trust out of range, `valid_to` before `valid_from`, self-link).
  - Behavioural rules: `link` is idempotent and raises `NotFound` for an unknown end and `StoreError` for a self-link; `unlink` of an absent link is a no-op; `update_state(valid_to="clear")` sets `valid_to` to `None`; `history(id, reader)` raises `NotFound` when the reader cannot read the item, lists `supersedes` entries for the item's own supersedes links, `superseded_by` entries for other items that supersede it, and `audit` entries for the item, all sorted by time, and omits entries whose other end the reader cannot read.

- [ ] **Step 1: Append the failing tests to the contract**

Append to `core/hivewise_core/testing/contract.py` (inside the class; also add `from hivewise_core.errors import StoreError` and `from hivewise_core.schema import Link, LinkType, Scope` and `from hivewise_core.testing.factories import BOB` to its imports):

```python
    # --- links, state and history -------------------------------------------------

    def test_link_and_unlink(self, store: Store) -> None:
        a, b = make_item(), make_item(claim="Deploys moved to Wednesday.")
        store.insert([a, b], actor="ingest")
        store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="ingest")
        store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="ingest")
        got = store.get(b.core.id, PLATFORM)
        assert got is not None and got.links == [Link(type=LinkType.SUPERSEDES, to_id=a.core.id)]
        store.unlink(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="withdrawal")
        store.unlink(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="withdrawal")
        got = store.get(b.core.id, PLATFORM)
        assert got is not None and got.links == []

    def test_link_rejects_unknown_end_and_self(self, store: Store) -> None:
        a = make_item()
        store.insert([a], actor="ingest")
        with pytest.raises(NotFound):
            store.link(a.core.id, LinkType.RELATED, "01ARZ3NDEKTSV4RRFFQ69G5FAV", actor="x")
        with pytest.raises(StoreError):
            store.link(a.core.id, LinkType.SUPERSEDES, a.core.id, actor="x")

    def test_update_state_changes_only_managed_fields(self, store: Store, clock: FakeClock) -> None:
        a = make_item()
        store.insert([a], actor="ingest")
        later = clock.tick(days=30)
        updated = store.update_state(a.core.id, status=Status.SUPERSEDED, valid_to=later, trust=0.9, flags=["wider_conflict"], actor="ingest")
        assert (updated.status, updated.valid_to, updated.trust, updated.flags) == (Status.SUPERSEDED, later, 0.9, ["wider_conflict"])
        assert updated.core == a.core
        cleared = store.update_state(a.core.id, valid_to="clear", actor="withdrawal")
        assert cleared.valid_to is None and cleared.status == Status.SUPERSEDED
        with pytest.raises(StoreError):
            store.update_state(a.core.id, trust=1.5, actor="x")
        with pytest.raises(StoreError):
            store.update_state(a.core.id, valid_to=a.core.valid_from.replace(year=2020), actor="x")
        assert [e.action for e in store.query_audit(item_id=a.core.id)] == ["insert", "update_state", "update_state"]

    def test_history_walks_the_supersede_chain_both_ways(self, store: Store, clock: FakeClock) -> None:
        a = make_item(claim="Deploys happen on Friday.")
        store.insert([a], actor="ingest")
        clock.tick(days=1)
        b = make_item(claim="Deploys happen on Tuesday.")
        store.insert([b], actor="ingest")
        store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="ingest")
        store.update_state(a.core.id, status=Status.SUPERSEDED, valid_to=clock.now, actor="ingest")
        clock.tick(days=1)
        c = make_item(claim="Deploys happen on Wednesday.")
        store.insert([c], actor="ingest")
        store.link(c.core.id, LinkType.SUPERSEDES, b.core.id, actor="ingest")
        entries = store.history(b.core.id, PLATFORM)
        kinds = [(e.kind, e.item_id) for e in entries if e.kind != "audit"]
        assert kinds == [("supersedes", a.core.id), ("superseded_by", c.core.id)]
        assert [e.time for e in entries] == sorted(e.time for e in entries)
        assert {e.action for e in entries if e.kind == "audit"} >= {"insert", "link:supersedes"}

    def test_history_and_get_hide_unreadable_link_ends(self, store: Store) -> None:
        org = make_item(scope=Scope(kind="org", id="acme"), claim="Retention is 90 days.")
        team = make_item(scope=Scope(kind="team", id="finance"), author=BOB, claim="Retention is 90 days for finance.")
        store.insert([org, team], actor="ingest")
        store.link(team.core.id, LinkType.REFINES, org.core.id, actor="ingest")
        store.link(org.core.id, LinkType.SUPERSEDES, team.core.id, actor="ingest")
        seen_by_platform = store.get(org.core.id, PLATFORM)
        assert seen_by_platform is not None and seen_by_platform.links == []
        seen_by_finance = store.get(org.core.id, FINANCE)
        assert seen_by_finance is not None and len(seen_by_finance.links) == 1
        assert [e for e in store.history(org.core.id, PLATFORM) if e.kind != "audit"] == []
        assert [e.item_id for e in store.history(org.core.id, FINANCE) if e.kind != "audit"] == [team.core.id]
        with pytest.raises(NotFound):
            store.history(team.core.id, PLATFORM)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest core/tests/test_memory_store.py -v -k "link or update_state or history"`
Expected: FAIL with `AttributeError: 'MemoryStore' object has no attribute 'link'`.

- [ ] **Step 3: Add `Item.replace` and the memory-store methods**

In `core/hivewise_core/schema.py`, add inside `class Item` after the validators, plus `from pydantic import ValidationError` and `from hivewise_core.errors import StoreError` at the top:

```python
    def replace(self, **update: Any) -> Item:
        """A revalidated copy with managed fields changed. Signed fields are never touched here."""
        data = self.model_dump(exclude={"content_hash"})
        data.update(update)
        try:
            return Item.model_validate(data)
        except ValidationError as exc:
            raise StoreError(str(exc)) from exc
```

Append to `core/hivewise_core/memory_store.py` inside `MemoryStore` (and add `from hivewise_core.errors import StoreError`, `from hivewise_core.schema import LIVE_STATUSES, Link`):

```python
    # --- links and state -----------------------------------------------------------

    def link(self, from_id: str, type: LinkType, to_id: str, *, actor: str) -> None:
        source = self._row(from_id)
        self._row(to_id)
        if from_id == to_id:
            raise StoreError("an item cannot link to itself")
        new = Link(type=type, to_id=to_id)
        if new in source.item.links:
            return
        source.item = source.item.replace(links=[*source.item.links, new])
        self._audit_write(actor, f"link:{type}", from_id)

    def unlink(self, from_id: str, type: LinkType, to_id: str, *, actor: str) -> None:
        source = self._row(from_id)
        target = Link(type=type, to_id=to_id)
        if target not in source.item.links:
            return
        source.item = source.item.replace(links=[link for link in source.item.links if link != target])
        self._audit_write(actor, f"unlink:{type}", from_id)

    def update_state(
        self,
        item_id: str,
        *,
        status: Status | None = None,
        valid_to: datetime | None | Literal["clear"] = None,
        trust: float | None = None,
        flags: Sequence[str] | None = None,
        actor: str,
    ) -> Item:
        row = self._row(item_id)
        update: dict[str, object] = {}
        if status is not None:
            update["status"] = status
        if valid_to == "clear":
            update["valid_to"] = None
        elif valid_to is not None:
            update["valid_to"] = valid_to
        if trust is not None:
            update["trust"] = trust
        if flags is not None:
            update["flags"] = list(flags)
        row.item = row.item.replace(**update)
        self._audit_write(actor, "update_state", item_id)
        return row.item

    # --- history -------------------------------------------------------------------

    def history(self, item_id: str, reader: Reader) -> list[HistoryEntry]:
        row = self._row(item_id)
        if not reader.can_read(row.item.core.scope):
            raise NotFound(item_id)
        entries: list[HistoryEntry] = []
        own_time = row.item.ingested_at or row.item.core.valid_from
        for link in row.item.links:
            if link.type != LinkType.SUPERSEDES:
                continue
            target = self._rows.get(link.to_id)
            if target is not None and reader.can_read(target.item.core.scope):
                entries.append(HistoryEntry(time=own_time, kind="supersedes", item_id=link.to_id))
        for other in self._rows.values():
            if other.item.core.id == item_id or not reader.can_read(other.item.core.scope):
                continue
            if any(l.type == LinkType.SUPERSEDES and l.to_id == item_id for l in other.item.links):
                entries.append(
                    HistoryEntry(
                        time=other.item.ingested_at or other.item.core.valid_from,
                        kind="superseded_by",
                        item_id=other.item.core.id,
                    )
                )
        for event in self._audit:
            if event.item_id == item_id:
                entries.append(HistoryEntry(time=event.time, kind="audit", item_id=item_id, action=event.action))
        entries.sort(key=lambda e: (e.time, e.kind))
        return entries
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest core/tests -v && uv run mypy && uv run ruff check core`
Expected: all PASS, mypy and ruff clean.

- [ ] **Step 5: Commit**

```bash
git add core
git commit -m "feat(core): links, state updates and history in the contract and memory store

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 6: Contract suite, part 3: search ranking, filters, as_of and neighbours

**Files:**
- Modify: `core/hivewise_core/testing/contract.py` (append tests), `core/hivewise_core/memory_store.py` (append `neighbours`)

**Interfaces:**
- Consumes: Task 4's `search` and `_rank`.
- Produces behavioural rules: an exact claim text query ranks that item in the top 3 among 20 items (the spec's contract requirement) and first in both adapters shipped in M1; `text=None, vector=None` returns newest `ingested_at` first; filters are conjunctive and `topics` is any-of; `as_of` returns items whose `valid_from <= as_of` and whose `valid_to` is `None` or `> as_of`, and includes `superseded` items; `neighbours(item, k, scopes)` never returns the item itself, only live statuses, only the given scopes, ranked by the item's claim as text and its vector; every hit carries `keyword_rank` and `vector_rank` where applicable.

- [ ] **Step 1: Append the failing tests to the contract**

Append inside `StoreContract` (add `from datetime import timedelta` and `from hivewise_core.schema import Kind` to the imports):

```python
    # --- search ----------------------------------------------------------------------

    CLAIMS = [
        "Deploys happen on Tuesday.",
        "Retention for finance tables is 90 days.",
        "The staging database is refreshed every Sunday night.",
        "Use the shared VPN profile for warehouse access.",
        "Alerts page the on-call engineer through the primary channel.",
        "Feature flags are cleaned up within two sprints of launch.",
        "The design review happens on Thursday afternoons.",
        "Secrets rotate every ninety days.",
        "Customer exports are rate limited to one per hour.",
        "Backups are verified by a restore drill each quarter.",
        "The mobile team owns the push notification service.",
        "Invoices are generated on the first business day of the month.",
        "Load tests run against the canary cluster only.",
        "New hires get repository access on their first day.",
        "Incident reviews are blameless and published internally.",
        "The search index rebuilds nightly at two in the morning.",
        "Payment retries stop after three attempts.",
        "Translations are frozen one week before release.",
        "The data warehouse uses UTC for every timestamp.",
        "Support tickets older than thirty days are archived.",
    ]

    def _seed(self, store: Store) -> list[Item]:
        items = [make_item(claim=c, topics=[c.split()[0].lower()]) for c in self.CLAIMS]
        store.insert(items, actor="ingest")
        return items

    def test_exact_text_query_ranks_the_item_first(self, store: Store) -> None:
        items = self._seed(store)
        for target in items:
            hits = store.search(SearchQuery(text=target.core.claim, k=5), SOLO)
            ids = [h.item.core.id for h in hits]
            assert ids.index(target.core.id) < 3, target.core.claim
            assert ids[0] == target.core.id, target.core.claim
            assert hits[0].keyword_rank == 1 and hits[0].vector_rank == 1

    def test_vector_only_query(self, store: Store, embedder: FakeEmbedder) -> None:
        items = self._seed(store)
        [vector] = embedder.embed(["secrets rotate every ninety days"])
        hits = store.search(SearchQuery(vector=vector, k=3), SOLO)
        assert hits[0].item.core.id == items[7].core.id
        assert hits[0].keyword_rank is None and hits[0].vector_rank == 1

    def test_no_query_returns_newest_first(self, store: Store, clock: FakeClock) -> None:
        a = make_item(claim="First.")
        store.insert([a], actor="ingest")
        clock.tick(hours=1)
        b = make_item(claim="Second.")
        store.insert([b], actor="ingest")
        assert [h.item.core.id for h in store.search(SearchQuery(k=2), SOLO)] == [b.core.id, a.core.id]

    def test_filters_are_conjunctive(self, store: Store) -> None:
        a = make_item(kind=Kind.DECISION, project="git@github.com:acme/api", topics=["deploys", "release"])
        b = make_item(kind=Kind.FACT, project="git@github.com:acme/api", topics=["deploys"], claim="Deploys need two approvals.")
        c = make_item(kind=Kind.DECISION, project="git@github.com:acme/web", topics=["release"], claim="Deploys ship on Tuesday for web.")
        store.insert([a, b, c], actor="ingest")
        q = SearchQuery(text="deploys", kinds={Kind.DECISION}, project="git@github.com:acme/api", k=10)
        assert [h.item.core.id for h in store.search(q, SOLO)] == [a.core.id]
        assert {h.item.core.id for h in store.search(SearchQuery(text="deploys", topics={"release"}, k=10), SOLO)} == {a.core.id, c.core.id}
        assert {h.item.core.id for h in store.search(SearchQuery(text="deploys", scopes={"team:platform"}, k=10), SOLO)} == {a.core.id, b.core.id, c.core.id}
        assert store.search(SearchQuery(text="deploys", scopes={"team:finance"}, k=10), SOLO) == []

    def test_date_filters(self, store: Store, clock: FakeClock) -> None:
        early = make_item(valid_from=clock.now - timedelta(days=100), claim="Deploys were on Friday.")
        store.insert([early], actor="ingest")
        clock.tick(days=10)
        late = make_item(valid_from=clock.now, claim="Deploys are on Tuesday.")
        store.insert([late], actor="ingest")
        assert [h.item.core.id for h in store.search(SearchQuery(text="deploys", valid_from=clock.now - timedelta(days=1)), SOLO)] == [late.core.id]
        assert [h.item.core.id for h in store.search(SearchQuery(text="deploys", valid_to=clock.now - timedelta(days=50)), SOLO)] == [early.core.id]
        assert [h.item.core.id for h in store.search(SearchQuery(text="deploys", ingested_from=clock.now), SOLO)] == [late.core.id]
        assert [h.item.core.id for h in store.search(SearchQuery(text="deploys", ingested_to=clock.now - timedelta(days=1)), SOLO)] == [early.core.id]

    def test_as_of_returns_what_was_true_then(self, store: Store) -> None:
        march = make_item(valid_from=make_item().core.valid_from.replace(month=3), claim="Deploys happen on Friday.")
        june = make_item(valid_from=make_item().core.valid_from.replace(month=6), claim="Deploys happen on Tuesday.")
        store.insert([march, june], actor="ingest")
        store.link(june.core.id, LinkType.SUPERSEDES, march.core.id, actor="ingest")
        store.update_state(march.core.id, status=Status.SUPERSEDED, valid_to=june.core.valid_from, actor="ingest")
        may = june.core.valid_from.replace(month=5)
        july = june.core.valid_from.replace(month=7)
        assert [h.item.core.id for h in store.search(SearchQuery(text="deploys", as_of=may), SOLO)] == [march.core.id]
        assert [h.item.core.id for h in store.search(SearchQuery(text="deploys", as_of=july), SOLO)] == [june.core.id]
        assert [h.item.core.id for h in store.search(SearchQuery(text="deploys"), SOLO)] == [june.core.id]

    def test_k_limits_results(self, store: Store) -> None:
        self._seed(store)
        assert len(store.search(SearchQuery(text="the", k=4), SOLO)) <= 4

    def test_neighbours_exclude_self_and_respect_scopes_and_status(self, store: Store) -> None:
        a = make_item(claim="Deploys happen on Tuesday.")
        b = make_item(claim="Deploys happen on Tuesday for the platform team.")
        c = make_item(claim="Deploys happen on Tuesday.", scope=Scope(kind="team", id="finance"), author=BOB)
        d = make_item(Status.SUPERSEDED, claim="Deploys happen on Tuesday, superseded.")
        store.insert([a, b, c, d], actor="ingest")
        ids = [h.item.core.id for h in store.neighbours(a, 10, ["team:platform"])]
        assert a.core.id not in ids and c.core.id not in ids and d.core.id not in ids
        assert ids[0] == b.core.id
        assert [h.item.core.id for h in store.neighbours(a, 10, ["team:platform", "team:finance"])][0] in {b.core.id, c.core.id}
```

Add `from hivewise_core.schema import Item` to the contract's imports for the `_seed` annotation.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest core/tests/test_memory_store.py -v -k "search or query or filters or as_of or neighbours or newest or k_limits"`
Expected: the search, filter and as_of tests PASS already (Task 4 implemented `search` in full); `test_neighbours_exclude_self_and_respect_scopes_and_status` FAILS with `AttributeError: 'MemoryStore' object has no attribute 'neighbours'`. If any search test fails, fix `_rank` or `_candidates_for_search` before adding `neighbours`.

- [ ] **Step 3: Add `neighbours` to the memory store**

Append inside `MemoryStore`:

```python
    def neighbours(self, item: Item, k: int, scopes: Sequence[str]) -> list[SearchHit]:
        wanted = set(scopes)
        rows = [
            r
            for r in self._rows.values()
            if r.item.core.id != item.core.id
            and r.item.status in LIVE_STATUSES
            and str(r.item.core.scope) in wanted
        ]
        vector = self._embedder.embed([item.core.claim])[0]
        return self._rank(rows, item.core.claim, vector, k, Reader(person_id="ingest", scopes=None))
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest core/tests -v && uv run mypy && uv run ruff check core`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add core
git commit -m "feat(core): search ranking, filters, as_of and neighbours in the contract

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 7: Contract suite, part 4: merge, erasure, tombstones, cursors and meta

**Files:**
- Modify: `core/hivewise_core/testing/contract.py` (append tests), `core/hivewise_core/memory_store.py` (append methods, remove the `# noqa: F401` markers), `core/tests/test_memory_store.py` (type the fixture as `Store`)

**Interfaces:**
- Consumes: Tasks 4 to 6.
- Produces behavioural rules: `merge` appends one `MergedSource` per source and one `Corroboration` when `corroborator` is not `None`, all stamped with `ingested_at = clock()`, returns the new entry ids, and is a no-op returning `[]` when `item_id` is already recorded on the target; `unmerge` removes the named entries; `forget` removes the row from `get`, keyword and vector search, removes every link to and from it on other items, restores a superseded predecessor to `active` with `valid_to` cleared when no other live item supersedes it, writes one `forget` tombstone per author key (plus the author-free one when `everyone=True`), lists co-contributors, audits `forget`, and raises `NotFound` afterwards; cursors round-trip; `has_tombstone` and `tombstones_since` see what `forget` and `put_tombstone` wrote; `get_meta()` reports the embedder's model id and dimension and a non-empty secret.

- [ ] **Step 1: Append the failing tests to the contract**

Append inside `StoreContract` (add `from hivewise_core.records import TombstoneKind, author_keys, keyed_hash` to the imports):

```python
    # --- merge -----------------------------------------------------------------------

    def test_merge_appends_once_per_item_id(self, store: Store, clock: FakeClock) -> None:
        target = make_item()
        dup = make_item(author=BOB, sources=[Source(type="slack", link="slack://m/9", excerpt="deploys tuesday", captured_at=clock.now)])
        store.insert([target], actor="ingest")
        clock.tick(minutes=1)
        entries = store.merge(target.core.id, dup.core.id, dup.core.sources, "p2", author=dup.core.author, content_hash=dup.content_hash, actor="ingest")
        assert len(entries) == 2
        got = store.get(target.core.id, SOLO)
        assert got is not None
        assert [m.item_id for m in got.merged_sources] == [dup.core.id]
        assert got.merged_sources[0].author == BOB and got.merged_sources[0].content_hash == dup.content_hash
        assert got.merged_sources[0].ingested_at == clock.now and got.merged_sources[0].source == dup.core.sources[0]
        assert [c.person_id for c in got.corroborated_by] == ["p2"]
        assert store.merge(target.core.id, dup.core.id, dup.core.sources, "p2", author=dup.core.author, content_hash=dup.content_hash, actor="ingest") == []
        again = store.get(target.core.id, SOLO)
        assert again is not None and len(again.merged_sources) == 1 and len(again.corroborated_by) == 1

    def test_merge_without_corroborator_and_unmerge(self, store: Store) -> None:
        target, dup = make_item(), make_item(author=Author(person_id=None, display_name="Carol", harvester_id="h3"))
        store.insert([target], actor="ingest")
        entries = store.merge(target.core.id, dup.core.id, dup.core.sources, None, author=dup.core.author, content_hash=dup.content_hash, actor="ingest")
        assert len(entries) == 1
        store.unmerge(target.core.id, entries, actor="erasure")
        got = store.get(target.core.id, SOLO)
        assert got is not None and got.merged_sources == [] and got.corroborated_by == []

    # --- erasure -----------------------------------------------------------------------

    def test_forget_removes_every_trace_and_tombstones_the_author(self, store: Store, embedder: FakeEmbedder) -> None:
        a = make_item(claim="Deploys happen on Friday.")
        b = make_item(claim="Deploys happen on Tuesday.")
        other = make_item(claim="Unrelated fact about retention.")
        store.insert([a, b, other], actor="ingest")
        store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="ingest")
        store.link(other.core.id, LinkType.RELATED, b.core.id, actor="ingest")
        store.update_state(a.core.id, status=Status.SUPERSEDED, valid_to=b.core.valid_from, actor="ingest")
        dup = make_item(author=BOB, claim="Deploys happen on Tuesday.")
        store.merge(b.core.id, dup.core.id, dup.core.sources, "p2", author=BOB, content_hash=dup.content_hash, actor="ingest")

        report = store.forget(b.core.id, actor="p1")

        assert report.removed and report.item_id == b.core.id
        assert report.restored == [a.core.id] and report.co_contributors == ["p2"]
        assert report.unlinked == 2 and report.tombstones == len(author_keys(b.core.author))
        assert store.get(b.core.id, SOLO) is None
        assert store.search(SearchQuery(text=b.core.claim, k=5), SOLO)[0].item.core.id != b.core.id
        [vec] = embedder.embed([b.core.claim])
        assert all(h.item.core.id != b.core.id for h in store.search(SearchQuery(vector=vec, k=5), SOLO))
        restored = store.get(a.core.id, SOLO)
        assert restored is not None and restored.status == Status.ACTIVE and restored.valid_to is None
        still = store.get(other.core.id, SOLO)
        assert still is not None and still.links == []
        secret = store.get_meta().secret
        assert store.has_tombstone(keyed_hash(secret, b.content_hash, "person:p1")) is not None
        assert store.has_tombstone(keyed_hash(secret, b.content_hash, "name:alice")) is not None
        assert store.has_tombstone(keyed_hash(secret, b.content_hash, "person:p2")) is None
        assert store.has_tombstone(keyed_hash(secret, b.content_hash, None)) is None
        assert [e.action for e in store.query_audit(item_id=b.core.id)][-1] == "forget"
        with pytest.raises(NotFound):
            store.forget(b.core.id, actor="p1")

    def test_forget_everyone_writes_the_author_free_tombstone(self, store: Store) -> None:
        a = make_item()
        store.insert([a], actor="ingest")
        report = store.forget(a.core.id, actor="admin", everyone=True)
        assert report.tombstones == len(author_keys(a.core.author)) + 1
        assert store.has_tombstone(keyed_hash(store.get_meta().secret, a.content_hash, None)) is not None

    def test_forget_keeps_a_predecessor_superseded_when_another_live_item_supersedes_it(self, store: Store) -> None:
        a, b, c = make_item(claim="Friday."), make_item(claim="Tuesday."), make_item(claim="Wednesday.")
        store.insert([a, b, c], actor="ingest")
        store.link(b.core.id, LinkType.SUPERSEDES, a.core.id, actor="ingest")
        store.link(c.core.id, LinkType.SUPERSEDES, a.core.id, actor="ingest")
        store.update_state(a.core.id, status=Status.SUPERSEDED, valid_to=b.core.valid_from, actor="ingest")
        report = store.forget(b.core.id, actor="p1")
        assert report.restored == []
        kept = store.get(a.core.id, SOLO)
        assert kept is not None and kept.status == Status.SUPERSEDED

    # --- supporting records ------------------------------------------------------------

    def test_cursors_round_trip(self, store: Store, clock: FakeClock) -> None:
        assert store.get_cursor("sessions", "person:p1") is None
        state = store.set_cursor("sessions", "person:p1", "2026-10-01T09:00:00Z|abc")
        assert state.cursor == "2026-10-01T09:00:00Z|abc" and state.updated_at == clock.now
        clock.tick(hours=1)
        store.set_cursor("sessions", "person:p1", "next")
        got = store.get_cursor("sessions", "person:p1")
        assert got is not None and got.cursor == "next" and got.updated_at == clock.now

    def test_tombstones_api(self, store: Store, clock: FakeClock) -> None:
        t0 = clock.now
        first = store.put_tombstone("01ARZ3NDEKTSV4RRFFQ69G5FAV", "k1", TombstoneKind.RETRACTION)
        clock.tick(days=1)
        store.put_tombstone("01ARZ3NDEKTSV4RRFFQ69G5FAW", "k2", TombstoneKind.FORGET)
        assert store.has_tombstone("k1") == first
        assert [t.keyed_hash for t in store.tombstones_since(t0 + timedelta(hours=1))] == ["k2"]

    def test_meta_reports_embedder_and_secret(self, store: Store, embedder: FakeEmbedder) -> None:
        meta = store.get_meta()
        assert meta.embedding_model == embedder.model_id and meta.embedding_dimension == embedder.dimension
        assert meta.schema_version == 1 and len(meta.secret) >= 32

    def test_capabilities_are_reported(self, store: Store) -> None:
        caps = store.capabilities
        assert isinstance(caps.vector_search, bool)
```

Add `from hivewise_core.schema import Author, Source` to the contract's imports.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest core/tests/test_memory_store.py -v -k "merge or forget or cursors or tombstones or meta or capabilities"`
Expected: merge, forget, cursor and tombstone tests FAIL with `AttributeError`; meta and capabilities PASS.

- [ ] **Step 3: Add the remaining memory-store methods**

Append inside `MemoryStore` (add `import uuid`, `from hivewise_core.records import author_keys, keyed_hash`, `from hivewise_core.schema import Corroboration, MergedSource`):

```python
    # --- merge -----------------------------------------------------------------------

    def merge(
        self,
        target_id: str,
        item_id: str,
        sources: Sequence[Source],
        corroborator: str | None,
        *,
        author: Author,
        content_hash: str,
        signer_key_id: str | None = None,
        actor: str,
    ) -> list[str]:
        row = self._row(target_id)
        if any(m.item_id == item_id for m in row.item.merged_sources):
            return []
        now = self._clock()
        new_sources = [
            MergedSource(
                entry_id=uuid.uuid4().hex,
                item_id=item_id,
                author=author,
                content_hash=content_hash,
                signer_key_id=signer_key_id,
                ingested_at=now,
                source=source,
            )
            for source in sources
        ]
        new_corroborations = (
            [Corroboration(entry_id=uuid.uuid4().hex, person_id=corroborator, signer_key_id=signer_key_id, ingested_at=now)]
            if corroborator is not None
            else []
        )
        row.item = row.item.replace(
            merged_sources=[*row.item.merged_sources, *new_sources],
            corroborated_by=[*row.item.corroborated_by, *new_corroborations],
        )
        self._audit_write(actor, "merge", target_id)
        return [m.entry_id for m in new_sources] + [c.entry_id for c in new_corroborations]

    def unmerge(self, target_id: str, entry_ids: Sequence[str], *, actor: str) -> None:
        row = self._row(target_id)
        drop = set(entry_ids)
        row.item = row.item.replace(
            merged_sources=[m for m in row.item.merged_sources if m.entry_id not in drop],
            corroborated_by=[c for c in row.item.corroborated_by if c.entry_id not in drop],
        )
        self._audit_write(actor, "unmerge", target_id)

    # --- erasure -------------------------------------------------------------------

    def forget(self, item_id: str, *, actor: str, everyone: bool = False) -> ErasureReport:
        row = self._row(item_id)
        item = row.item
        unlinked = len(item.links)
        predecessors = [link.to_id for link in item.links if link.type == LinkType.SUPERSEDES]
        for other in self._rows.values():
            if other.item.core.id == item_id:
                continue
            kept = [link for link in other.item.links if link.to_id != item_id]
            if len(kept) != len(other.item.links):
                unlinked += len(other.item.links) - len(kept)
                other.item = other.item.replace(links=kept)
        del self._rows[item_id]
        restored: list[str] = []
        for predecessor_id in predecessors:
            predecessor = self._rows.get(predecessor_id)
            if predecessor is None or predecessor.item.status != Status.SUPERSEDED:
                continue
            still_superseded = any(
                r.item.status in LIVE_STATUSES
                and any(l.type == LinkType.SUPERSEDES and l.to_id == predecessor_id for l in r.item.links)
                for r in self._rows.values()
            )
            if not still_superseded:
                predecessor.item = predecessor.item.replace(status=Status.ACTIVE, valid_to=None)
                restored.append(predecessor_id)
        keys: list[str | None] = [*author_keys(item.core.author)]
        if everyone:
            keys.append(None)
        for key in keys:
            self.put_tombstone(item_id, keyed_hash(self._meta.secret, item.content_hash, key), TombstoneKind.FORGET)
        self._audit_write(actor, "forget", item_id)
        return ErasureReport(
            item_id=item_id,
            removed=True,
            tombstones=len(keys),
            unlinked=unlinked,
            restored=restored,
            co_contributors=sorted({c.person_id for c in item.corroborated_by}),
        )

    # --- cursors and tombstones --------------------------------------------------------

    def get_cursor(self, connector: str, scope: str) -> ConnectorState | None:
        return self._cursors.get((connector, scope))

    def set_cursor(self, connector: str, scope: str, cursor: str) -> ConnectorState:
        state = ConnectorState(connector=connector, scope=scope, cursor=cursor, updated_at=self._clock())
        self._cursors[(connector, scope)] = state
        return state

    def put_tombstone(self, item_id: str, keyed_hash: str, kind: TombstoneKind) -> Tombstone:
        stone = Tombstone(item_id=item_id, keyed_hash=keyed_hash, kind=kind, time=self._clock())
        self._tombstones[keyed_hash] = stone
        return stone

    def has_tombstone(self, keyed_hash: str) -> Tombstone | None:
        return self._tombstones.get(keyed_hash)

    def tombstones_since(self, since: datetime) -> list[Tombstone]:
        return sorted((t for t in self._tombstones.values() if t.time >= since), key=lambda t: t.time)
```

The parameter named `keyed_hash` in `put_tombstone` and `has_tombstone` shadows the imported function inside those two methods only; `forget` calls the function before entering them, so this is safe. Remove the `# noqa: F401` markers added in Task 4. In `core/tests/test_memory_store.py`, change the fixture's return annotation to `Store` and import it from `hivewise_core.store`; mypy now confirms `MemoryStore` satisfies the protocol.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest core/tests -v && uv run mypy && uv run ruff check core && uv run ruff format --check core`
Expected: all PASS; mypy confirms `MemoryStore` is a `Store`.

- [ ] **Step 5: Commit**

```bash
git add core
git commit -m "feat(core): merge, erasure, tombstones and cursors complete the contract suite

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 8: Model layer providers and kb.toml

**Files:**
- Modify: `core/hivewise_core/models.py` (append `Completer`, `FakeCompleter`, `OpenAICompatibleEmbedder`), `core/tests/test_models.py` (append)
- Create: `core/hivewise_core/config.py`, `core/tests/test_config.py`

**Interfaces:**
- Consumes: Task 3's `Embedder` and `FakeEmbedder`, Task 2's `ConfigError`.
- Produces, in `hivewise_core.models`:
  - `class Completer(Protocol)`: `model_id: str`; `complete_json(prompt: str, schema: dict[str, Any]) -> dict[str, Any]`
  - `class FakeCompleter`: `__init__(self, responses: Sequence[dict[str, Any]])`, `model_id = "fake-completer-v1"`, returns responses in order and raises `HivewiseError` when exhausted; records every prompt in `self.prompts`
  - `class OpenAICompatibleEmbedder`: `__init__(self, *, base_url: str, model: str, dimension: int, api_key: str | None = None, client: httpx.Client | None = None)`; `model_id` is the model name; POSTs `{base_url}/embeddings` with `{"model": model, "input": texts}`, returns vectors ordered by the response `index`, raises `HivewiseError` on a non-2xx status or a wrong vector length. Covers Ollama and vLLM, which serve the same endpoint.
- In `hivewise_core.config`:
  - `class StoreConfig(BaseModel)`: `adapter: Literal["sqlite"] = "sqlite"`, `path: str = "kb.sqlite"`
  - `class EmbedConfig(BaseModel)`: `provider: Literal["fake", "openai"] = "fake"`, `model: str = "fake-hash-v1"`, `dimension: int = 64`, `base_url: str = "http://localhost:11434/v1"`, `api_key_env: str = "HIVEWISE_EMBED_API_KEY"`
  - `class SoloConfig(BaseModel)`: `person_id: str = "solo"`, `display_name: str = "Me"`, `harvester_id: str = "kb-cli"`, `scope: str = "person:solo"`
  - `class Config(BaseModel)`: `store: StoreConfig`, `models: ModelsConfig` where `ModelsConfig` has `embed: EmbedConfig`, `solo: SoloConfig`
  - `CONFIG_FILENAME = "kb.toml"`, `default_config_toml() -> str`, `load_config(directory: Path) -> Config` (raises `ConfigError` when the file is missing or invalid), `build_embedder(config: EmbedConfig) -> Embedder`

- [ ] **Step 1: Write the failing tests**

Append to `core/tests/test_models.py`:

```python
import httpx

from hivewise_core.errors import HivewiseError
from hivewise_core.models import Completer, FakeCompleter, OpenAICompatibleEmbedder


def test_fake_completer_returns_responses_in_order_then_fails() -> None:
    c: Completer = FakeCompleter([{"label": "duplicate"}, {"label": "contradicts"}])
    assert c.complete_json("p1", {"type": "object"}) == {"label": "duplicate"}
    assert c.complete_json("p2", {"type": "object"}) == {"label": "contradicts"}
    assert isinstance(c, FakeCompleter) and c.prompts == ["p1", "p2"]
    with pytest.raises(HivewiseError):
        c.complete_json("p3", {})


def test_openai_compatible_embedder_posts_and_orders_by_index() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["json"] = request.read()
        return httpx.Response(
            200,
            json={"data": [{"index": 1, "embedding": [0.0, 1.0]}, {"index": 0, "embedding": [1.0, 0.0]}]},
        )

    e = OpenAICompatibleEmbedder(
        base_url="http://llm.local/v1", model="nomic-embed-text", dimension=2, api_key="k",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert e.embed(["a", "b"]) == [[1.0, 0.0], [0.0, 1.0]]
    assert seen["url"] == "http://llm.local/v1/embeddings" and seen["auth"] == "Bearer k"
    assert b'"input":["a","b"]' in bytes(seen["json"])  # type: ignore[arg-type]
    assert e.model_id == "nomic-embed-text" and e.dimension == 2


def test_openai_compatible_embedder_rejects_bad_status_and_dimension() -> None:
    bad = OpenAICompatibleEmbedder(
        base_url="http://llm.local/v1", model="m", dimension=3,
        client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500, text="boom"))),
    )
    with pytest.raises(HivewiseError):
        bad.embed(["a"])
    short = OpenAICompatibleEmbedder(
        base_url="http://llm.local/v1", model="m", dimension=3,
        client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}]}))),
    )
    with pytest.raises(HivewiseError):
        short.embed(["a"])
```

`core/tests/test_config.py`:

```python
from pathlib import Path

import pytest

from hivewise_core.config import CONFIG_FILENAME, Config, build_embedder, default_config_toml, load_config
from hivewise_core.errors import ConfigError
from hivewise_core.models import FakeEmbedder, OpenAICompatibleEmbedder


def test_default_config_round_trips(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text(default_config_toml())
    cfg = load_config(tmp_path)
    assert cfg.store.adapter == "sqlite" and cfg.store.path == "kb.sqlite"
    assert cfg.models.embed.provider == "fake" and cfg.models.embed.dimension == 64
    assert cfg.solo.person_id == "solo" and cfg.solo.scope == "person:solo"


def test_missing_and_malformed_config_raise(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(tmp_path)
    (tmp_path / CONFIG_FILENAME).write_text("[models.embed]\nprovider = 'carrier-pigeon'\n")
    with pytest.raises(ConfigError):
        load_config(tmp_path)
    (tmp_path / CONFIG_FILENAME).write_text("this is not toml = = =")
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_build_embedder_by_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = build_embedder(Config().models.embed)
    assert isinstance(fake, FakeEmbedder) and fake.dimension == 64
    monkeypatch.setenv("HIVEWISE_EMBED_API_KEY", "secret")
    cfg = Config.model_validate({"models": {"embed": {"provider": "openai", "model": "nomic-embed-text", "dimension": 768}}})
    live = build_embedder(cfg.models.embed)
    assert isinstance(live, OpenAICompatibleEmbedder) and live.model_id == "nomic-embed-text" and live.dimension == 768
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest core/tests/test_models.py core/tests/test_config.py -v`
Expected: FAIL with `ImportError: cannot import name 'Completer'` and `ModuleNotFoundError: No module named 'hivewise_core.config'`.

- [ ] **Step 3: Write the providers and the config module**

Append to `core/hivewise_core/models.py` (add `from typing import Any` and `import httpx` and `from hivewise_core.errors import HivewiseError` at the top):

```python
class Completer(Protocol):
    model_id: str

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]: ...


class FakeCompleter:
    """Returns scripted JSON responses in order. Test-only."""

    model_id = "fake-completer-v1"

    def __init__(self, responses: Sequence[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.prompts: list[str] = []

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        self.prompts.append(prompt)
        if not self._responses:
            raise HivewiseError("FakeCompleter has no responses left")
        return self._responses.pop(0)


class OpenAICompatibleEmbedder:
    """POST /embeddings against any OpenAI-compatible server, including Ollama and vLLM."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        dimension: int,
        api_key: str | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.model_id = model
        self.dimension = dimension
        self._url = base_url.rstrip("/") + "/embeddings"
        headers = {"authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = client or httpx.Client(timeout=60.0, headers=headers)
        if client is not None and api_key:
            self._client.headers["authorization"] = f"Bearer {api_key}"

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        response = self._client.post(self._url, json={"model": self.model_id, "input": list(texts)})
        if response.status_code // 100 != 2:
            raise HivewiseError(f"embedding request failed: {response.status_code} {response.text[:200]}")
        rows = sorted(response.json()["data"], key=lambda row: int(row["index"]))
        vectors = [[float(x) for x in row["embedding"]] for row in rows]
        if len(vectors) != len(texts) or any(len(v) != self.dimension for v in vectors):
            raise HivewiseError("embedding response has the wrong shape for the configured dimension")
        return vectors
```

`core/hivewise_core/config.py`:

```python
"""kb.toml: the one config file for a Hivewise installation."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hivewise_core.errors import ConfigError
from hivewise_core.models import Embedder, FakeEmbedder, OpenAICompatibleEmbedder

CONFIG_FILENAME = "kb.toml"


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StoreConfig(_Section):
    adapter: Literal["sqlite"] = "sqlite"
    path: str = "kb.sqlite"


class EmbedConfig(_Section):
    provider: Literal["fake", "openai"] = "fake"
    model: str = "fake-hash-v1"
    dimension: int = Field(default=64, ge=2)
    base_url: str = "http://localhost:11434/v1"
    api_key_env: str = "HIVEWISE_EMBED_API_KEY"


class ModelsConfig(_Section):
    embed: EmbedConfig = Field(default_factory=EmbedConfig)


class SoloConfig(_Section):
    person_id: str = "solo"
    display_name: str = "Me"
    harvester_id: str = "kb-cli"
    scope: str = "person:solo"


class Config(_Section):
    store: StoreConfig = Field(default_factory=StoreConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    solo: SoloConfig = Field(default_factory=SoloConfig)


def default_config_toml() -> str:
    return (
        "# Hivewise configuration. See docs/superpowers/specs for what each role does.\n"
        "[store]\n"
        'adapter = "sqlite"\n'
        'path = "kb.sqlite"\n'
        "\n"
        "[models.embed]\n"
        '# "fake" is offline and deterministic. "openai" works with any OpenAI-compatible\n'
        "# endpoint, including Ollama (http://localhost:11434/v1) and vLLM.\n"
        'provider = "fake"\n'
        'model = "fake-hash-v1"\n'
        "dimension = 64\n"
        'base_url = "http://localhost:11434/v1"\n'
        'api_key_env = "HIVEWISE_EMBED_API_KEY"\n'
        "\n"
        "[solo]\n"
        'person_id = "solo"\n'
        'display_name = "Me"\n'
        'harvester_id = "kb-cli"\n'
        'scope = "person:solo"\n'
    )


def load_config(directory: Path) -> Config:
    path = directory / CONFIG_FILENAME
    if not path.exists():
        raise ConfigError(f"{path} not found; run `kb init` first")
    try:
        data = tomllib.loads(path.read_text())
        return Config.model_validate(data)
    except (tomllib.TOMLDecodeError, ValidationError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def build_embedder(config: EmbedConfig) -> Embedder:
    if config.provider == "fake":
        return FakeEmbedder(dimension=config.dimension)
    return OpenAICompatibleEmbedder(
        base_url=config.base_url,
        model=config.model,
        dimension=config.dimension,
        api_key=os.environ.get(config.api_key_env),
    )
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest core/tests -v && uv run mypy && uv run ruff check core`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add core
git commit -m "feat(core): completer protocol, OpenAI-compatible embedder and kb.toml config

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 9: SQLite connection, migrations and the embedder-mismatch guard

**Files:**
- Create: `adapters/sqlite/hivewise_sqlite/migrations/0001_init.sql`, `adapters/sqlite/hivewise_sqlite/connection.py`, `adapters/sqlite/tests/test_connection.py`
- Modify: `adapters/sqlite/pyproject.toml` (include the `.sql` file in the wheel)

**Interfaces:**
- Consumes: Task 3's `Embedder`, `KBMeta`; Task 2's `EmbedderMismatch`, `SCHEMA_VERSION`.
- Produces, in `hivewise_sqlite.connection`:
  - `open_connection(path: str | Path) -> sqlite3.Connection`: WAL mode for file paths, foreign keys on, `row_factory = sqlite3.Row`, sqlite-vec loaded, extension loading switched off again
  - `apply_migrations(conn) -> int`: applies every `migrations/NNNN_*.sql` whose number is above `meta.db_version`, inside one transaction each, and returns the resulting version
  - `ensure_meta(conn, embedder: Embedder) -> KBMeta`: on an empty store writes `embedding_model`, `embedding_dimension`, `schema_version`, `secret` into `meta` and creates `items_vec` with the embedder's dimension; on an existing store compares model id and dimension and raises `EmbedderMismatch` before anything else runs
  - `MIGRATIONS_DIR: Path`
- The tables every later task writes to: `meta`, `items`, `links`, `merged_sources`, `corroborations`, `audit`, `tombstones`, `cursors`, `items_fts` (FTS5), `items_vec` (vec0 with `distance_metric=cosine`, so `distance = 1 - cosine`, created by `ensure_meta`). Datetimes are stored as ISO 8601 strings in UTC with `+00:00`, so string order is time order.

- [ ] **Step 1: Write the failing tests**

`adapters/sqlite/tests/test_connection.py`:

```python
import sqlite3
from pathlib import Path

import pytest

from hivewise_core.errors import EmbedderMismatch
from hivewise_core.models import FakeEmbedder
from hivewise_sqlite.connection import apply_migrations, ensure_meta, open_connection


def tables(conn: sqlite3.Connection) -> set[str]:
    return {r["name"] for r in conn.execute("select name from sqlite_master where type in ('table','view')")}


def test_open_loads_vec_and_fts(tmp_path: Path) -> None:
    conn = open_connection(tmp_path / "kb.sqlite")
    assert conn.execute("select vec_version()").fetchone()[0].startswith("v")
    assert conn.execute("pragma journal_mode").fetchone()[0] == "wal"
    assert conn.execute("pragma foreign_keys").fetchone()[0] == 1


def test_migrations_create_tables_and_are_idempotent(tmp_path: Path) -> None:
    conn = open_connection(tmp_path / "kb.sqlite")
    assert apply_migrations(conn) == 1
    assert {"meta", "items", "links", "merged_sources", "corroborations", "audit", "tombstones", "cursors", "items_fts"} <= tables(conn)
    assert apply_migrations(conn) == 1
    assert conn.execute("select value from meta where key='db_version'").fetchone()[0] == "1"


def test_ensure_meta_creates_then_verifies(tmp_path: Path) -> None:
    path = tmp_path / "kb.sqlite"
    conn = open_connection(path)
    apply_migrations(conn)
    meta = ensure_meta(conn, FakeEmbedder(dimension=16))
    assert meta.embedding_model == "fake-hash-v1" and meta.embedding_dimension == 16 and len(meta.secret) == 64
    assert "items_vec" in tables(conn)
    conn.close()
    again = open_connection(path)
    apply_migrations(again)
    assert ensure_meta(again, FakeEmbedder(dimension=16)) == meta
    with pytest.raises(EmbedderMismatch):
        ensure_meta(again, FakeEmbedder(dimension=32))

    class Other(FakeEmbedder):
        model_id = "other-model"

    with pytest.raises(EmbedderMismatch):
        ensure_meta(again, Other(dimension=16))


def test_in_memory_store_works(tmp_path: Path) -> None:
    conn = open_connection(":memory:")
    apply_migrations(conn)
    ensure_meta(conn, FakeEmbedder(dimension=8))
    conn.execute("insert into items_vec(id, embedding) values ('a', ?)", (sqlite_serialize([1.0] + [0.0] * 7),))
    assert conn.execute("select count(*) from items_vec").fetchone()[0] == 1


def sqlite_serialize(vector: list[float]) -> bytes:
    import sqlite_vec

    return bytes(sqlite_vec.serialize_float32(vector))
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest adapters/sqlite/tests/test_connection.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'hivewise_sqlite.connection'`.

- [ ] **Step 3: Write the migration, the connection module and the wheel include**

`adapters/sqlite/hivewise_sqlite/migrations/0001_init.sql`:

```sql
-- Hivewise SQLite schema, version 1. Datetimes are ISO 8601 UTC strings.
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
  id                  TEXT PRIMARY KEY,
  core_json           TEXT NOT NULL,
  canonical           BLOB NOT NULL,
  content_hash        TEXT NOT NULL,
  signature           TEXT,
  signer_key_id       TEXT,
  status              TEXT NOT NULL,
  kind                TEXT NOT NULL,
  scope               TEXT NOT NULL,
  project             TEXT,
  claim               TEXT NOT NULL,
  topics_json         TEXT NOT NULL,
  author_person_id    TEXT,
  valid_from          TEXT NOT NULL,
  valid_to            TEXT,
  trust               REAL NOT NULL,
  flags_json          TEXT NOT NULL,
  ingested_at         TEXT,
  question_state_json TEXT
);
CREATE INDEX IF NOT EXISTS items_scope_status ON items(scope, status);
CREATE INDEX IF NOT EXISTS items_content_hash ON items(content_hash);
CREATE INDEX IF NOT EXISTS items_ingested_at ON items(ingested_at);

CREATE TABLE IF NOT EXISTS links (
  from_id TEXT NOT NULL,
  type    TEXT NOT NULL,
  to_id   TEXT NOT NULL,
  PRIMARY KEY (from_id, type, to_id)
);
CREATE INDEX IF NOT EXISTS links_to ON links(to_id);

CREATE TABLE IF NOT EXISTS merged_sources (
  entry_id      TEXT PRIMARY KEY,
  target_id     TEXT NOT NULL,
  item_id       TEXT NOT NULL,
  author_json   TEXT NOT NULL,
  content_hash  TEXT NOT NULL,
  signer_key_id TEXT,
  ingested_at   TEXT NOT NULL,
  source_json   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS merged_sources_target ON merged_sources(target_id);
CREATE INDEX IF NOT EXISTS merged_sources_item ON merged_sources(item_id);

CREATE TABLE IF NOT EXISTS corroborations (
  entry_id      TEXT PRIMARY KEY,
  target_id     TEXT NOT NULL,
  person_id     TEXT NOT NULL,
  signer_key_id TEXT,
  ingested_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS corroborations_target ON corroborations(target_id);

CREATE TABLE IF NOT EXISTS audit (
  seq          INTEGER PRIMARY KEY AUTOINCREMENT,
  time         TEXT NOT NULL,
  actor        TEXT NOT NULL,
  on_behalf_of TEXT,
  action       TEXT NOT NULL,
  item_id      TEXT
);
CREATE INDEX IF NOT EXISTS audit_item ON audit(item_id);

CREATE TABLE IF NOT EXISTS tombstones (
  keyed_hash TEXT PRIMARY KEY,
  item_id    TEXT NOT NULL,
  kind       TEXT NOT NULL,
  time       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cursors (
  connector  TEXT NOT NULL,
  scope      TEXT NOT NULL,
  cursor     TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (connector, scope)
);

CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
  id UNINDEXED,
  claim,
  topics,
  tokenize = 'unicode61'
);
```

`adapters/sqlite/hivewise_sqlite/connection.py`:

```python
"""Opening a Hivewise SQLite file: extensions, pragmas, migrations and KBMeta."""

from __future__ import annotations

import re
import secrets
import sqlite3
from pathlib import Path

import sqlite_vec

from hivewise_core.errors import EmbedderMismatch
from hivewise_core.models import Embedder
from hivewise_core.records import KBMeta
from hivewise_core.schema import SCHEMA_VERSION

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_NAME = re.compile(r"^(\d{4})_.*\.sql$")


def open_connection(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level="DEFERRED")
    conn.row_factory = sqlite3.Row
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    conn.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def _db_version(conn: sqlite3.Connection) -> int:
    has_meta = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
    if not has_meta:
        return 0
    row = conn.execute("SELECT value FROM meta WHERE key='db_version'").fetchone()
    return int(row["value"]) if row else 0


def apply_migrations(conn: sqlite3.Connection) -> int:
    current = _db_version(conn)
    for file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        match = _MIGRATION_NAME.match(file.name)
        if match is None:
            continue
        number = int(match.group(1))
        if number <= current:
            continue
        with conn:
            conn.executescript(file.read_text())
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('db_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(number),),
            )
        current = number
    return current


def _read_meta(conn: sqlite3.Connection) -> dict[str, str]:
    return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM meta")}


def ensure_meta(conn: sqlite3.Connection, embedder: Embedder) -> KBMeta:
    existing = _read_meta(conn)
    if "embedding_model" in existing:
        meta = KBMeta(
            embedding_model=existing["embedding_model"],
            embedding_dimension=int(existing["embedding_dimension"]),
            schema_version=int(existing["item_schema_version"]),
            secret=existing["secret"],
        )
        if meta.embedding_model != embedder.model_id or meta.embedding_dimension != embedder.dimension:
            raise EmbedderMismatch(
                f"store was built with {meta.embedding_model}/{meta.embedding_dimension}, "
                f"got {embedder.model_id}/{embedder.dimension}; re-embed before switching models"
            )
        return meta
    meta = KBMeta(
        embedding_model=embedder.model_id,
        embedding_dimension=embedder.dimension,
        schema_version=SCHEMA_VERSION,
        secret=secrets.token_hex(32),
    )
    with conn:
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [
                ("embedding_model", meta.embedding_model),
                ("embedding_dimension", str(meta.embedding_dimension)),
                ("item_schema_version", str(meta.schema_version)),
                ("secret", meta.secret),
            ],
        )
        conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS items_vec USING vec0("
            f"id TEXT PRIMARY KEY, embedding float[{meta.embedding_dimension}] distance_metric=cosine)"
        )
    return meta
```

In `adapters/sqlite/pyproject.toml`, under `[tool.hatch.build.targets.wheel]`, add `include = ["hivewise_sqlite/**/*.py", "hivewise_sqlite/migrations/*.sql"]` so the SQL ships in the wheel.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run pytest adapters/sqlite/tests/test_connection.py -v && uv run mypy && uv run ruff check adapters`
Expected: 4 PASS. If `vec_version` fails, the interpreter is wrong; see Task 1 Step 4.

- [ ] **Step 5: Commit**

```bash
git add adapters/sqlite
git commit -m "feat(sqlite): connection, migrations and KBMeta with embedder mismatch guard

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 10: SqliteStore passes the contract suite

**Files:**
- Create: `adapters/sqlite/hivewise_sqlite/rows.py`, `adapters/sqlite/hivewise_sqlite/store.py`, `adapters/sqlite/tests/test_sqlite_store.py`
- Modify: `adapters/sqlite/hivewise_sqlite/__init__.py` (export `SqliteStore`)

**Interfaces:**
- Consumes: Task 9's `open_connection`, `apply_migrations`, `ensure_meta`; Task 3's `Store` protocol and types; Task 7's complete contract; `hivewise_core.ranking`.
- Produces: `class SqliteStore` in `hivewise_sqlite.store`, constructed as `SqliteStore(path: str | Path, embedder: Embedder, *, clock: Clock | None = None)`, with `close()`. It satisfies `Store` and passes every `StoreContract` test. Vector search runs a vec0 KNN with `k = min(total rows, 4096)` and keeps only ids that passed the SQL filter, so nothing outside the reader's scopes or the requested statuses reaches fusion. Keyword search is an FTS5 `OR` query over the normalised tokens of the text, ordered by `bm25`, filtered the same way.

- [ ] **Step 1: Write the adapter test module**

`adapters/sqlite/tests/test_sqlite_store.py`:

```python
from pathlib import Path

import pytest

from hivewise_core.models import FakeEmbedder
from hivewise_core.store import Store
from hivewise_core.testing.contract import StoreContract
from hivewise_core.testing.factories import FakeClock
from hivewise_sqlite.store import SqliteStore


class TestSqliteStoreOnDisk(StoreContract):
    @pytest.fixture
    def store(self, embedder: FakeEmbedder, clock: FakeClock, tmp_path: Path) -> Store:
        return SqliteStore(tmp_path / "kb.sqlite", embedder, clock=clock)


class TestSqliteStoreInMemory(StoreContract):
    @pytest.fixture
    def store(self, embedder: FakeEmbedder, clock: FakeClock) -> Store:
        return SqliteStore(":memory:", embedder, clock=clock)


def test_reopen_sees_the_same_items(tmp_path: Path) -> None:
    from hivewise_core.store import SearchQuery
    from hivewise_core.testing.factories import SOLO, make_item

    path = tmp_path / "kb.sqlite"
    first = SqliteStore(path, FakeEmbedder(16))
    item = make_item()
    first.insert([item], actor="ingest")
    first.close()
    second = SqliteStore(path, FakeEmbedder(16))
    assert second.get(item.core.id, SOLO) is not None
    assert [h.item.core.id for h in second.search(SearchQuery(text=item.core.claim), SOLO)] == [item.core.id]
    assert second.get_meta() == first.get_meta()
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest adapters/sqlite/tests/test_sqlite_store.py -v`
Expected: FAIL at collection with `ModuleNotFoundError: No module named 'hivewise_sqlite.store'`.

- [ ] **Step 3: Write the row codec and the store**

`adapters/sqlite/hivewise_sqlite/rows.py`:

```python
"""Item <-> SQLite row conversion. Signed core travels as JSON plus indexed columns."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from hivewise_core.schema import (
    Corroboration,
    Item,
    Link,
    MergedSource,
    QuestionState,
    SignedCore,
    Status,
    canonical_signed_json,
)


def dt_to_s(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def s_to_dt(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def item_to_params(item: Item) -> dict[str, Any]:
    core = item.core
    return {
        "id": core.id,
        "core_json": core.model_dump_json(),
        "canonical": canonical_signed_json(core),
        "content_hash": item.content_hash,
        "signature": item.signature,
        "signer_key_id": item.signer_key_id,
        "status": item.status.value,
        "kind": core.kind.value,
        "scope": str(core.scope),
        "project": core.project,
        "claim": core.claim,
        "topics_json": json.dumps(core.topics),
        "author_person_id": core.author.person_id,
        "valid_from": dt_to_s(core.valid_from),
        "valid_to": dt_to_s(item.valid_to),
        "trust": item.trust,
        "flags_json": json.dumps(item.flags),
        "ingested_at": dt_to_s(item.ingested_at),
        "question_state_json": item.question_state.model_dump_json() if item.question_state else None,
    }


def row_to_item(
    row: sqlite3.Row,
    links: list[Link],
    merged: list[MergedSource],
    corroborations: list[Corroboration],
) -> Item:
    return Item(
        core=SignedCore.model_validate_json(row["core_json"]),
        signature=row["signature"],
        signer_key_id=row["signer_key_id"],
        status=Status(row["status"]),
        valid_to=s_to_dt(row["valid_to"]),
        links=links,
        merged_sources=merged,
        corroborated_by=corroborations,
        trust=row["trust"],
        flags=json.loads(row["flags_json"]),
        ingested_at=s_to_dt(row["ingested_at"]),
        question_state=QuestionState.model_validate_json(row["question_state_json"]) if row["question_state_json"] else None,
    )
```

`adapters/sqlite/hivewise_sqlite/store.py`:

```python
"""SQLite implementation of the Hivewise Store: FTS5 keywords, sqlite-vec vectors, RRF fusion."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import sqlite_vec

from hivewise_core.errors import CandidateError, NotFound, StoreError
from hivewise_core.models import Embedder
from hivewise_core.ranking import boost, reciprocal_rank_fusion
from hivewise_core.records import (
    AuditEvent,
    ConnectorState,
    KBMeta,
    Tombstone,
    TombstoneKind,
    author_keys,
    keyed_hash,
)
from hivewise_core.schema import (
    LIVE_STATUSES,
    SERVABLE_STATUSES,
    Approval,
    Author,
    Corroboration,
    Item,
    Link,
    LinkType,
    MergedSource,
    SignedCore,
    Source,
    Status,
    canonical_signed_json,
    normalise_claim,
)
from hivewise_core.store import (
    Capabilities,
    Clock,
    ErasureReport,
    HistoryEntry,
    InsertOutcome,
    InsertResult,
    Reader,
    SearchHit,
    SearchQuery,
)
from hivewise_sqlite.connection import apply_migrations, ensure_meta, open_connection
from hivewise_sqlite.rows import dt_to_s, item_to_params, row_to_item, s_to_dt

_KNN_CAP = 4096

_INSERT_ITEM = """
INSERT INTO items (id, core_json, canonical, content_hash, signature, signer_key_id, status, kind, scope,
  project, claim, topics_json, author_person_id, valid_from, valid_to, trust, flags_json, ingested_at,
  question_state_json)
VALUES (:id, :core_json, :canonical, :content_hash, :signature, :signer_key_id, :status, :kind, :scope,
  :project, :claim, :topics_json, :author_person_id, :valid_from, :valid_to, :trust, :flags_json, :ingested_at,
  :question_state_json)
ON CONFLICT(id) DO UPDATE SET
  core_json = excluded.core_json, canonical = excluded.canonical, content_hash = excluded.content_hash,
  signature = excluded.signature, signer_key_id = excluded.signer_key_id, status = excluded.status,
  kind = excluded.kind, scope = excluded.scope, project = excluded.project, claim = excluded.claim,
  topics_json = excluded.topics_json, author_person_id = excluded.author_person_id,
  valid_from = excluded.valid_from, valid_to = excluded.valid_to, trust = excluded.trust,
  flags_json = excluded.flags_json, ingested_at = excluded.ingested_at,
  question_state_json = excluded.question_state_json
"""


class SqliteStore:
    def __init__(self, path: str | Path, embedder: Embedder, *, clock: Clock | None = None) -> None:
        self._conn = open_connection(path)
        apply_migrations(self._conn)
        self._meta = ensure_meta(self._conn, embedder)
        self._embedder = embedder
        self._clock: Clock = clock or (lambda: datetime.now(UTC))

    def close(self) -> None:
        self._conn.close()

    # --- helpers -------------------------------------------------------------------

    def _now(self) -> datetime:
        return self._clock()

    def _audit_write(self, actor: str, action: str, item_id: str | None) -> None:
        self._conn.execute(
            "INSERT INTO audit(time, actor, on_behalf_of, action, item_id) VALUES (?, ?, NULL, ?, ?)",
            (dt_to_s(self._now()), actor, action, item_id),
        )

    def _fetch(self, item_id: str) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()

    def _require(self, item_id: str) -> sqlite3.Row:
        row = self._fetch(item_id)
        if row is None:
            raise NotFound(item_id)
        return row

    def _links(self, item_id: str) -> list[Link]:
        rows = self._conn.execute("SELECT type, to_id FROM links WHERE from_id = ? ORDER BY rowid", (item_id,))
        return [Link(type=LinkType(r["type"]), to_id=r["to_id"]) for r in rows]

    def _merged(self, item_id: str) -> list[MergedSource]:
        rows = self._conn.execute("SELECT * FROM merged_sources WHERE target_id = ? ORDER BY rowid", (item_id,))
        return [
            MergedSource(
                entry_id=r["entry_id"],
                item_id=r["item_id"],
                author=Author.model_validate_json(r["author_json"]),
                content_hash=r["content_hash"],
                signer_key_id=r["signer_key_id"],
                ingested_at=datetime.fromisoformat(r["ingested_at"]),
                source=Source.model_validate_json(r["source_json"]),
            )
            for r in rows
        ]

    def _corroborations(self, item_id: str) -> list[Corroboration]:
        rows = self._conn.execute("SELECT * FROM corroborations WHERE target_id = ? ORDER BY rowid", (item_id,))
        return [
            Corroboration(
                entry_id=r["entry_id"],
                person_id=r["person_id"],
                signer_key_id=r["signer_key_id"],
                ingested_at=datetime.fromisoformat(r["ingested_at"]),
            )
            for r in rows
        ]

    def _scope_of(self, item_id: str) -> str | None:
        row = self._conn.execute("SELECT scope FROM items WHERE id = ?", (item_id,)).fetchone()
        return None if row is None else str(row["scope"])

    def _load(self, row: sqlite3.Row, reader: Reader | None) -> Item:
        item_id = row["id"]
        links = self._links(item_id)
        if reader is not None:
            links = [l for l in links if (scope := self._scope_of(l.to_id)) is not None and reader.can_read(scope)]
        return row_to_item(row, links, self._merged(item_id), self._corroborations(item_id))

    def _vector_blob(self, text: str) -> bytes:
        return bytes(sqlite_vec.serialize_float32(self._embedder.embed([text])[0]))

    def _write(self, item: Item) -> None:
        """Upsert the item row and its FTS and vector entries. Links live in their own table."""
        params = item_to_params(item)
        self._conn.execute(_INSERT_ITEM, params)
        self._conn.execute("DELETE FROM items_fts WHERE id = ?", (item.core.id,))
        self._conn.execute(
            "INSERT INTO items_fts(id, claim, topics) VALUES (?, ?, ?)",
            (item.core.id, item.core.claim, " ".join(item.core.topics)),
        )
        self._conn.execute("DELETE FROM items_vec WHERE id = ?", (item.core.id,))
        self._conn.execute(
            "INSERT INTO items_vec(id, embedding) VALUES (?, ?)", (item.core.id, self._vector_blob(item.core.claim))
        )

    def _delete_rows(self, item_id: str) -> None:
        for table in ("items_fts", "items_vec", "items"):
            self._conn.execute(f"DELETE FROM {table} WHERE id = ?", (item_id,))
        self._conn.execute("DELETE FROM merged_sources WHERE target_id = ?", (item_id,))
        self._conn.execute("DELETE FROM corroborations WHERE target_id = ?", (item_id,))

    # --- candidates ----------------------------------------------------------------

    def put_candidate(self, item: Item) -> None:
        if item.status != Status.CANDIDATE or item.core.approval is not None:
            raise CandidateError("put_candidate takes an unapproved item with status candidate")
        if self._fetch(item.core.id) is not None:
            raise CandidateError(f"{item.core.id} already exists")
        with self._conn:
            self._write(item)
            self._audit_write(item.core.author.person_id or item.core.author.harvester_id, "put_candidate", item.core.id)

    def _candidate(self, item_id: str) -> Item:
        item = self._load(self._require(item_id), None)
        if item.status != Status.CANDIDATE:
            raise CandidateError(f"{item_id} is not a candidate")
        return item

    def edit_candidate(self, item_id: str, core: SignedCore) -> Item:
        item = self._candidate(item_id)
        if item.core.approval is not None:
            raise CandidateError("only unapproved candidates can be edited")
        if core.id != item_id:
            raise CandidateError("edit_candidate cannot change the id")
        edited = item.model_copy(update={"core": core})
        with self._conn:
            self._write(edited)
            self._audit_write(core.author.person_id or core.author.harvester_id, "edit_candidate", item_id)
        return edited

    def list_candidates(self, reviewer: str) -> list[Item]:
        rows = self._conn.execute(
            "SELECT * FROM items WHERE status = 'candidate' AND author_person_id = ? ORDER BY id", (reviewer,)
        ).fetchall()
        return [self._load(r, None) for r in rows]

    def discard_candidate(self, item_id: str, *, actor: str) -> None:
        self._candidate(item_id)
        with self._conn:
            self._delete_rows(item_id)
            self._audit_write(actor, "discard_candidate", item_id)

    def approve(self, item_id: str, approver: str) -> Item:
        item = self._candidate(item_id)
        if item.core.approval is not None:
            raise CandidateError("approve takes an unapproved candidate")
        core = item.core.model_copy(update={"approval": Approval(approver=approver, approved_at=self._now())})
        approved = item.model_copy(update={"core": core})
        with self._conn:
            self._write(approved)
            self._audit_write(approver, "approve", item_id)
        return approved

    # --- insert --------------------------------------------------------------------

    def insert(self, items: Sequence[Item], *, actor: str) -> list[InsertResult]:
        for item in items:
            if item.status == Status.CANDIDATE:
                raise CandidateError("insert takes items whose status ingest already decided")
        results: list[InsertResult] = []
        staged: list[Item] = []
        rejected: list[str] = []
        for item in items:
            row = self._fetch(item.core.id)
            if row is None:
                staged.append(item)
                results.append(InsertResult(id=item.core.id, outcome=InsertOutcome.CREATED))
                continue
            same = bytes(row["canonical"]) == canonical_signed_json(item.core)
            if row["status"] == Status.CANDIDATE.value and same:
                staged.append(item)
                results.append(InsertResult(id=item.core.id, outcome=InsertOutcome.PROMOTED))
            elif same:
                results.append(InsertResult(id=item.core.id, outcome=InsertOutcome.NOOP))
            else:
                rejected.append(item.core.id)
                results.append(InsertResult(id=item.core.id, outcome=InsertOutcome.REJECTED, reason="id_conflict"))
        now = self._now()
        with self._conn:
            for item in staged:
                self._write(item.model_copy(update={"ingested_at": now}))
                self._audit_write(actor, "insert", item.core.id)
            for item_id in rejected:
                self._audit_write(actor, "reject_id_conflict", item_id)
        return results

    # --- links and state -----------------------------------------------------------

    def link(self, from_id: str, type: LinkType, to_id: str, *, actor: str) -> None:
        self._require(from_id)
        self._require(to_id)
        if from_id == to_id:
            raise StoreError("an item cannot link to itself")
        with self._conn:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO links(from_id, type, to_id) VALUES (?, ?, ?)", (from_id, type.value, to_id)
            )
            if cursor.rowcount:
                self._audit_write(actor, f"link:{type}", from_id)

    def unlink(self, from_id: str, type: LinkType, to_id: str, *, actor: str) -> None:
        self._require(from_id)
        with self._conn:
            cursor = self._conn.execute(
                "DELETE FROM links WHERE from_id = ? AND type = ? AND to_id = ?", (from_id, type.value, to_id)
            )
            if cursor.rowcount:
                self._audit_write(actor, f"unlink:{type}", from_id)

    def update_state(
        self,
        item_id: str,
        *,
        status: Status | None = None,
        valid_to: datetime | None | Literal["clear"] = None,
        trust: float | None = None,
        flags: Sequence[str] | None = None,
        actor: str,
    ) -> Item:
        item = self._load(self._require(item_id), None)
        update: dict[str, object] = {}
        if status is not None:
            update["status"] = status
        if valid_to == "clear":
            update["valid_to"] = None
        elif valid_to is not None:
            update["valid_to"] = valid_to
        if trust is not None:
            update["trust"] = trust
        if flags is not None:
            update["flags"] = list(flags)
        changed = item.replace(**update)
        with self._conn:
            self._write(changed)
            self._audit_write(actor, "update_state", item_id)
        return changed

    # --- reads ---------------------------------------------------------------------

    def get(self, item_id: str, reader: Reader) -> Item | None:
        row = self._fetch(item_id)
        if row is None or not reader.can_read(str(row["scope"])):
            return None
        return self._load(row, reader)

    def _filtered_ids(self, query: SearchQuery, reader: Reader) -> list[str]:
        statuses = query.statuses
        if statuses is None:
            statuses = set(SERVABLE_STATUSES) | ({Status.SUPERSEDED} if query.as_of else set())
        where: list[str] = [f"status IN ({','.join('?' * len(statuses))})"]
        params: list[Any] = [s.value for s in statuses]
        scopes: set[str] | None = None
        if reader.scopes is not None:
            scopes = set(reader.scopes)
        if query.scopes is not None:
            scopes = set(query.scopes) if scopes is None else scopes & set(query.scopes)
        if scopes is not None:
            if not scopes:
                return []
            where.append(f"scope IN ({','.join('?' * len(scopes))})")
            params.extend(sorted(scopes))
        if query.kinds is not None:
            where.append(f"kind IN ({','.join('?' * len(query.kinds))})")
            params.extend(k.value for k in query.kinds)
        if query.project is not None:
            where.append("project = ?")
            params.append(query.project)
        if query.topics is not None:
            where.append(
                f"EXISTS (SELECT 1 FROM json_each(items.topics_json) WHERE value IN ({','.join('?' * len(query.topics))}))"
            )
            params.extend(sorted(query.topics))
        if query.valid_from is not None:
            where.append("valid_from >= ?")
            params.append(dt_to_s(query.valid_from))
        if query.valid_to is not None:
            where.append("valid_from <= ?")
            params.append(dt_to_s(query.valid_to))
        if query.ingested_from is not None:
            where.append("ingested_at IS NOT NULL AND ingested_at >= ?")
            params.append(dt_to_s(query.ingested_from))
        if query.ingested_to is not None:
            where.append("ingested_at IS NOT NULL AND ingested_at <= ?")
            params.append(dt_to_s(query.ingested_to))
        if query.as_of is not None:
            as_of = dt_to_s(query.as_of)
            where.append("valid_from <= ? AND (valid_to IS NULL OR valid_to > ?)")
            params.extend([as_of, as_of])
        sql = f"SELECT id FROM items WHERE {' AND '.join(where)} ORDER BY ingested_at DESC, id"
        return [r["id"] for r in self._conn.execute(sql, params)]

    def _keyword_ranking(self, text: str, allowed: set[str]) -> list[str]:
        tokens = [t.replace('"', "") for t in normalise_claim(text).split()]
        tokens = [t for t in tokens if t]
        if not tokens:
            return []
        match = " OR ".join(f'"{t}"' for t in tokens)
        rows = self._conn.execute(
            "SELECT id FROM items_fts WHERE items_fts MATCH ? ORDER BY bm25(items_fts), id", (match,)
        )
        return [r["id"] for r in rows if r["id"] in allowed]

    def _vector_ranking(self, vector: Sequence[float], allowed: set[str]) -> list[str]:
        total = self._conn.execute("SELECT count(*) AS n FROM items_vec").fetchone()["n"]
        if not total:
            return []
        k = max(1, min(int(total), _KNN_CAP))
        rows = self._conn.execute(
            "SELECT id, distance FROM items_vec WHERE embedding MATCH ? AND k = ? ORDER BY distance, id",
            (bytes(sqlite_vec.serialize_float32(list(vector))), k),
        )
        return [r["id"] for r in rows if r["id"] in allowed and float(r["distance"]) < 1.0]

    def _hits(
        self,
        ordered_ids: Iterable[str],
        keyword: list[str],
        vec: list[str],
        scores: dict[str, float],
        reader: Reader | None,
        k: int,
    ) -> list[SearchHit]:
        now = self._now()
        hits: list[SearchHit] = []
        for item_id in ordered_ids:
            row = self._fetch(item_id)
            if row is None:
                continue
            item = self._load(row, reader)
            hits.append(
                SearchHit(
                    item=item,
                    score=boost(scores.get(item_id, 0.0), trust=item.trust, ingested_at=item.ingested_at, now=now),
                    keyword_rank=keyword.index(item_id) + 1 if item_id in keyword else None,
                    vector_rank=vec.index(item_id) + 1 if item_id in vec else None,
                )
            )
        hits.sort(key=lambda h: (-h.score, h.item.core.id))
        return hits[:k]

    def _rank(
        self, allowed_ids: list[str], text: str | None, vector: Sequence[float] | None, k: int, reader: Reader | None
    ) -> list[SearchHit]:
        allowed = set(allowed_ids)
        if text is None and vector is None:
            return self._hits(allowed_ids[:k], [], [], {}, reader, k)
        keyword = self._keyword_ranking(text, allowed) if text is not None else []
        query_vector = vector if vector is not None else self._embedder.embed([text or ""])[0]
        vec = self._vector_ranking(query_vector, allowed)
        fused = reciprocal_rank_fusion([keyword, vec])
        return self._hits(list(fused), keyword, vec, fused, reader, k)

    def search(self, query: SearchQuery, reader: Reader) -> list[SearchHit]:
        return self._rank(self._filtered_ids(query, reader), query.text, query.vector, query.k, reader)

    def neighbours(self, item: Item, k: int, scopes: Sequence[str]) -> list[SearchHit]:
        if not scopes:
            return []
        rows = self._conn.execute(
            f"SELECT id FROM items WHERE id != ? AND status IN ({','.join('?' * len(LIVE_STATUSES))}) "
            f"AND scope IN ({','.join('?' * len(scopes))}) ORDER BY ingested_at DESC, id",
            [item.core.id, *(s.value for s in LIVE_STATUSES), *scopes],
        )
        allowed = [r["id"] for r in rows]
        vector = self._embedder.embed([item.core.claim])[0]
        return self._rank(allowed, item.core.claim, vector, k, None)

    def history(self, item_id: str, reader: Reader) -> list[HistoryEntry]:
        row = self._require(item_id)
        if not reader.can_read(str(row["scope"])):
            raise NotFound(item_id)
        own_time = s_to_dt(row["ingested_at"]) or datetime.fromisoformat(row["valid_from"])
        entries: list[HistoryEntry] = []
        for link in self._links(item_id):
            if link.type != LinkType.SUPERSEDES:
                continue
            scope = self._scope_of(link.to_id)
            if scope is not None and reader.can_read(scope):
                entries.append(HistoryEntry(time=own_time, kind="supersedes", item_id=link.to_id))
        superseders = self._conn.execute(
            "SELECT i.id, i.ingested_at, i.valid_from, i.scope FROM links l JOIN items i ON i.id = l.from_id "
            "WHERE l.to_id = ? AND l.type = 'supersedes'",
            (item_id,),
        )
        for s in superseders:
            if reader.can_read(str(s["scope"])):
                when = s_to_dt(s["ingested_at"]) or datetime.fromisoformat(s["valid_from"])
                entries.append(HistoryEntry(time=when, kind="superseded_by", item_id=s["id"]))
        for event in self.query_audit(item_id=item_id):
            entries.append(HistoryEntry(time=event.time, kind="audit", item_id=item_id, action=event.action))
        entries.sort(key=lambda e: (e.time, e.kind))
        return entries

    # --- merge -----------------------------------------------------------------------

    def merge(
        self,
        target_id: str,
        item_id: str,
        sources: Sequence[Source],
        corroborator: str | None,
        *,
        author: Author,
        content_hash: str,
        signer_key_id: str | None = None,
        actor: str,
    ) -> list[str]:
        self._require(target_id)
        already = self._conn.execute(
            "SELECT 1 FROM merged_sources WHERE target_id = ? AND item_id = ?", (target_id, item_id)
        ).fetchone()
        if already:
            return []
        now = dt_to_s(self._now())
        entry_ids: list[str] = []
        with self._conn:
            for source in sources:
                entry_id = uuid.uuid4().hex
                self._conn.execute(
                    "INSERT INTO merged_sources(entry_id, target_id, item_id, author_json, content_hash, "
                    "signer_key_id, ingested_at, source_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (entry_id, target_id, item_id, author.model_dump_json(), content_hash, signer_key_id, now,
                     source.model_dump_json()),
                )
                entry_ids.append(entry_id)
            if corroborator is not None:
                entry_id = uuid.uuid4().hex
                self._conn.execute(
                    "INSERT INTO corroborations(entry_id, target_id, person_id, signer_key_id, ingested_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (entry_id, target_id, corroborator, signer_key_id, now),
                )
                entry_ids.append(entry_id)
            self._audit_write(actor, "merge", target_id)
        return entry_ids

    def unmerge(self, target_id: str, entry_ids: Sequence[str], *, actor: str) -> None:
        self._require(target_id)
        marks = ",".join("?" * len(entry_ids))
        with self._conn:
            if entry_ids:
                self._conn.execute(f"DELETE FROM merged_sources WHERE target_id = ? AND entry_id IN ({marks})", (target_id, *entry_ids))
                self._conn.execute(f"DELETE FROM corroborations WHERE target_id = ? AND entry_id IN ({marks})", (target_id, *entry_ids))
            self._audit_write(actor, "unmerge", target_id)

    # --- erasure -------------------------------------------------------------------

    def forget(self, item_id: str, *, actor: str, everyone: bool = False) -> ErasureReport:
        item = self._load(self._require(item_id), None)
        predecessors = [l.to_id for l in item.links if l.type == LinkType.SUPERSEDES]
        with self._conn:
            outgoing = self._conn.execute("DELETE FROM links WHERE from_id = ?", (item_id,)).rowcount
            incoming = self._conn.execute("DELETE FROM links WHERE to_id = ?", (item_id,)).rowcount
            self._delete_rows(item_id)
            restored: list[str] = []
            for predecessor_id in predecessors:
                row = self._fetch(predecessor_id)
                if row is None or row["status"] != Status.SUPERSEDED.value:
                    continue
                still = self._conn.execute(
                    f"SELECT 1 FROM links l JOIN items i ON i.id = l.from_id WHERE l.to_id = ? AND l.type = 'supersedes' "
                    f"AND i.status IN ({','.join('?' * len(LIVE_STATUSES))})",
                    (predecessor_id, *(s.value for s in LIVE_STATUSES)),
                ).fetchone()
                if still is None:
                    predecessor = self._load(row, None).replace(status=Status.ACTIVE, valid_to=None)
                    self._write(predecessor)
                    restored.append(predecessor_id)
            keys: list[str | None] = [*author_keys(item.core.author)]
            if everyone:
                keys.append(None)
            for key in keys:
                self.put_tombstone(item_id, keyed_hash(self._meta.secret, item.content_hash, key), TombstoneKind.FORGET)
            self._audit_write(actor, "forget", item_id)
        return ErasureReport(
            item_id=item_id,
            removed=True,
            tombstones=len(keys),
            unlinked=int(outgoing) + int(incoming),
            restored=restored,
            co_contributors=sorted({c.person_id for c in item.corroborated_by}),
        )

    # --- supporting records ----------------------------------------------------------

    def get_cursor(self, connector: str, scope: str) -> ConnectorState | None:
        row = self._conn.execute(
            "SELECT * FROM cursors WHERE connector = ? AND scope = ?", (connector, scope)
        ).fetchone()
        if row is None:
            return None
        return ConnectorState(connector=row["connector"], scope=row["scope"], cursor=row["cursor"],
                              updated_at=datetime.fromisoformat(row["updated_at"]))

    def set_cursor(self, connector: str, scope: str, cursor: str) -> ConnectorState:
        state = ConnectorState(connector=connector, scope=scope, cursor=cursor, updated_at=self._now())
        with self._conn:
            self._conn.execute(
                "INSERT INTO cursors(connector, scope, cursor, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(connector, scope) DO UPDATE SET cursor = excluded.cursor, updated_at = excluded.updated_at",
                (connector, scope, cursor, dt_to_s(state.updated_at)),
            )
        return state

    def append_audit(self, event: AuditEvent) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO audit(time, actor, on_behalf_of, action, item_id) VALUES (?, ?, ?, ?, ?)",
                (dt_to_s(event.time), event.actor, event.on_behalf_of, event.action, event.item_id),
            )

    def query_audit(self, *, item_id: str | None = None, since: datetime | None = None) -> list[AuditEvent]:
        where, params = ["1 = 1"], []
        if item_id is not None:
            where.append("item_id = ?")
            params.append(item_id)
        if since is not None:
            where.append("time >= ?")
            params.append(dt_to_s(since))
        rows = self._conn.execute(f"SELECT * FROM audit WHERE {' AND '.join(where)} ORDER BY seq", params)
        return [
            AuditEvent(time=datetime.fromisoformat(r["time"]), actor=r["actor"], on_behalf_of=r["on_behalf_of"],
                       action=r["action"], item_id=r["item_id"])
            for r in rows
        ]

    def put_tombstone(self, item_id: str, keyed_hash: str, kind: TombstoneKind) -> Tombstone:
        stone = Tombstone(item_id=item_id, keyed_hash=keyed_hash, kind=kind, time=self._now())
        with self._conn:
            self._conn.execute(
                "INSERT INTO tombstones(keyed_hash, item_id, kind, time) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(keyed_hash) DO UPDATE SET item_id = excluded.item_id, kind = excluded.kind, time = excluded.time",
                (keyed_hash, item_id, kind.value, dt_to_s(stone.time)),
            )
        return stone

    def has_tombstone(self, keyed_hash: str) -> Tombstone | None:
        row = self._conn.execute("SELECT * FROM tombstones WHERE keyed_hash = ?", (keyed_hash,)).fetchone()
        if row is None:
            return None
        return Tombstone(item_id=row["item_id"], keyed_hash=row["keyed_hash"], kind=TombstoneKind(row["kind"]),
                         time=datetime.fromisoformat(row["time"]))

    def tombstones_since(self, since: datetime) -> list[Tombstone]:
        rows = self._conn.execute("SELECT * FROM tombstones WHERE time >= ? ORDER BY time, keyed_hash", (dt_to_s(since),))
        return [
            Tombstone(item_id=r["item_id"], keyed_hash=r["keyed_hash"], kind=TombstoneKind(r["kind"]),
                      time=datetime.fromisoformat(r["time"]))
            for r in rows
        ]

    def get_meta(self) -> KBMeta:
        return self._meta

    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(vector_search=True, row_level_security=False, history_rewrite=False)
```

Nested `with self._conn:` blocks appear where `forget` calls `put_tombstone`; sqlite3's connection context manager only commits on the outermost exit when `isolation_level` is set, and nested entry does not open a second transaction, so this is correct. `json` is imported for `_filtered_ids`'s topics clause and `item_to_params`; if ruff flags it unused in `store.py`, remove the import there.

`adapters/sqlite/hivewise_sqlite/__init__.py`:

```python
"""Hivewise SQLite adapter package."""

from hivewise_sqlite.store import SqliteStore

__all__ = ["SqliteStore"]
```

- [ ] **Step 4: Run the full suite against SQLite**

Run: `uv run pytest adapters/sqlite -v && uv run pytest && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: every `StoreContract` test passes twice (on disk and in memory), plus the reopen test. Likely first-run failures and their causes:
- `test_exact_text_query_ranks_the_item_first`: a shorter claim sharing a rare token outranks the exact one in bm25. Check that `items_fts` has one row per item (edit paths delete before insert) and that the query is an `OR` of every token.
- `test_history_*`: times compare unequal because `ingested_at` round-tripped without `+00:00`. `dt_to_s` must always call `astimezone(UTC)`.
- `test_forget_*`: `unlinked` counts differ. `rowcount` on `DELETE` is reliable in Python's sqlite3; make sure outgoing links are counted before `_delete_rows`.

- [ ] **Step 5: Commit**

```bash
git add adapters/sqlite
git commit -m "feat(sqlite): SqliteStore passes the full store contract

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 11: The `kb` CLI: init, add, search, status, forget

**Files:**
- Create: `harvester/hivewise_harvester/solo.py`, `harvester/hivewise_harvester/cli.py`, `harvester/tests/test_cli.py`
- Modify: `adapters/sqlite/hivewise_sqlite/store.py` (add `counts_by_status`)

**Interfaces:**
- Consumes: Task 8's `load_config`, `default_config_toml`, `build_embedder`, `CONFIG_FILENAME`; Task 10's `SqliteStore`; Task 3's `Reader`, `SearchQuery`; Task 2's schema; `author_keys` and `keyed_hash` from Task 3.
- Produces:
  - `SqliteStore.counts_by_status() -> dict[str, int]` (adapter-specific, not part of the `Store` protocol; the CLI is bound to SQLite in solo mode).
  - `hivewise_harvester.solo.Solo` dataclass with `config`, `store`, `reader`, `author`, `scope`, and `open_solo(directory: Path) -> Solo`.
  - `hivewise_harvester.cli.app`, a typer application with commands `init`, `add`, `search`, `status`, `forget`; every command takes `--dir PATH` (default `.`). Exit codes: `0` success, `1` configuration or lookup error with the message on stderr, `2` when `add` is blocked by a tombstone.
  - `kb add` performs the two ingest checks M1 can do without a classifier: an exact `content_hash` match among live items in the solo scope reports `already present: <id>` and inserts nothing; a tombstone match under any of the solo author's keys or the author-free key prints `blocked: ...` and exits 2. Everything else is M2's ingest.

- [ ] **Step 1: Write the failing tests**

`harvester/tests/test_cli.py`:

```python
import json
from importlib.metadata import entry_points
from pathlib import Path

from typer.testing import CliRunner

from hivewise_harvester.cli import app

runner = CliRunner()


def run(*args: str) -> tuple[int, str]:
    result = runner.invoke(app, list(args))
    return result.exit_code, result.output


def test_init_add_search_status_forget_round_trip(tmp_path: Path) -> None:
    d = str(tmp_path)
    code, out = run("init", "--dir", d)
    assert code == 0 and (tmp_path / "kb.toml").exists() and (tmp_path / "kb.sqlite").exists()

    code, out = run("add", "Deploys happen on Tuesday.", "--topic", "deploys", "--dir", d)
    assert code == 0 and out.startswith("created "), out
    item_id = out.split()[1]

    code, out = run("add", "deploys happen on tuesday", "--dir", d)
    assert code == 0 and out.strip() == f"already present: {item_id}"

    code, out = run("search", "tuesday deploys", "--dir", d)
    assert code == 0 and item_id in out and "Deploys happen on Tuesday." in out

    code, out = run("status", "--json", "--dir", d)
    data = json.loads(out)
    assert data["counts"] == {"active": 1}
    assert data["embedding"] == {"model": "fake-hash-v1", "dimension": 64}
    assert data["text_leaves_machine"] == []

    code, out = run("forget", item_id, "--dir", d)
    assert code == 0 and "forgot" in out and "2 tombstones" in out

    code, out = run("search", "tuesday deploys", "--dir", d)
    assert code == 0 and item_id not in out and "no results" in out

    code, out = run("add", "Deploys happen on Tuesday.", "--dir", d)
    assert code == 2 and "blocked" in out


def test_add_accepts_kind_project_and_explicit_valid_from(tmp_path: Path) -> None:
    d = str(tmp_path)
    run("init", "--dir", d)
    code, out = run(
        "add", "We chose Postgres for the ledger.", "--kind", "decision", "--project", "git@github.com:acme/ledger",
        "--valid-from", "2026-09-01", "--dir", d,
    )
    assert code == 0
    code, out = run("search", "ledger postgres", "--json", "--dir", d)
    [hit] = json.loads(out)
    assert hit["kind"] == "decision" and hit["project"] == "git@github.com:acme/ledger"
    assert hit["valid_from"].startswith("2026-09-01") and hit["valid_from_explicit"] is True


def test_init_refuses_to_overwrite_and_commands_need_init(tmp_path: Path) -> None:
    d = str(tmp_path)
    assert run("search", "anything", "--dir", d)[0] == 1
    assert run("init", "--dir", d)[0] == 0
    code, out = run("init", "--dir", d)
    assert code == 1 and "exists" in out


def test_forget_unknown_id_is_a_clean_error(tmp_path: Path) -> None:
    d = str(tmp_path)
    run("init", "--dir", d)
    code, out = run("forget", "01ARZ3NDEKTSV4RRFFQ69G5FAV", "--dir", d)
    assert code == 1 and "not found" in out.lower()


def test_kb_and_hive_scripts_are_registered() -> None:
    names = {ep.name for ep in entry_points(group="console_scripts") if ep.value.startswith("hivewise_harvester")}
    assert {"kb", "hive"} <= names
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest harvester/tests/test_cli.py -v`
Expected: FAIL at collection with `ModuleNotFoundError: No module named 'hivewise_harvester.cli'`.

- [ ] **Step 3: Write `counts_by_status`, `solo.py` and `cli.py`**

Append to `SqliteStore` in `adapters/sqlite/hivewise_sqlite/store.py`:

```python
    def counts_by_status(self) -> dict[str, int]:
        rows = self._conn.execute("SELECT status, count(*) AS n FROM items GROUP BY status ORDER BY status")
        return {str(r["status"]): int(r["n"]) for r in rows}
```

`harvester/hivewise_harvester/solo.py`:

```python
"""Solo mode: one person, one SQLite file, no auth."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from hivewise_core.config import Config, build_embedder, load_config
from hivewise_core.schema import Author, Scope
from hivewise_core.store import Reader
from hivewise_sqlite.store import SqliteStore


@dataclass
class Solo:
    config: Config
    store: SqliteStore
    reader: Reader
    author: Author
    scope: Scope


def open_solo(directory: Path) -> Solo:
    config = load_config(directory)
    embedder = build_embedder(config.models.embed)
    store = SqliteStore(directory / config.store.path, embedder)
    solo = config.solo
    return Solo(
        config=config,
        store=store,
        reader=Reader(person_id=solo.person_id, scopes=None),
        author=Author(person_id=solo.person_id, display_name=solo.display_name, harvester_id=solo.harvester_id),
        scope=Scope.parse(solo.scope),
    )
```

`harvester/hivewise_harvester/cli.py`:

```python
"""The kb command line. M1 ships init, add, search, status and forget."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from hivewise_core.config import CONFIG_FILENAME, default_config_toml
from hivewise_core.errors import HivewiseError, NotFound
from hivewise_core.records import author_keys, keyed_hash
from hivewise_core.schema import EXCERPT_MAX, Item, Kind, SignedCore, Source, Status, new_item_id
from hivewise_core.store import SearchQuery
from hivewise_harvester.solo import Solo, open_solo

app = typer.Typer(help="Hivewise: a team knowledge base harvested from your own work.", no_args_is_help=True)

DirOption = Annotated[Path, typer.Option("--dir", help="Directory holding kb.toml", show_default=False)]


def _with_solo(directory: Path, body: Callable[[Solo], int]) -> None:
    try:
        solo = open_solo(directory)
    except HivewiseError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    try:
        code = body(solo)
    except NotFound as exc:
        typer.echo(f"not found: {exc}", err=True)
        raise typer.Exit(1) from exc
    except HivewiseError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    finally:
        solo.store.close()
    if code:
        raise typer.Exit(code)


@app.command()
def init(directory: DirOption = Path(".")) -> None:
    """Create kb.toml and an empty SQLite store in DIRECTORY."""
    path = directory / CONFIG_FILENAME
    if path.exists():
        typer.echo(f"{path} already exists; refusing to overwrite", err=True)
        raise typer.Exit(1)
    directory.mkdir(parents=True, exist_ok=True)
    path.write_text(default_config_toml())

    def body(solo: Solo) -> int:
        typer.echo(f"initialised {path} and {directory / solo.config.store.path}")
        return 0

    _with_solo(directory, body)


@app.command()
def add(
    claim: str,
    kind: Annotated[Kind, typer.Option(help="fact, decision, how-to or preference")] = Kind.FACT,
    topic: Annotated[list[str] | None, typer.Option(help="Repeatable topic tag")] = None,
    project: Annotated[str | None, typer.Option(help="Normalised git remote URL or folder name")] = None,
    source_link: Annotated[str, typer.Option(help="Where this claim came from")] = "manual://kb-add",
    valid_from: Annotated[datetime | None, typer.Option(help="When the claim started to hold, e.g. 2026-09-01")] = None,
    directory: DirOption = Path("."),
) -> None:
    """Add one claim by hand. It is approved by you and written immediately."""

    def body(solo: Solo) -> int:
        now = datetime.now(UTC)
        explicit = valid_from is not None
        starts = (valid_from.replace(tzinfo=UTC) if valid_from and valid_from.tzinfo is None else valid_from) or now
        core = SignedCore(
            id=new_item_id(),
            kind=kind,
            claim=claim,
            topics=topic or [],
            project=project,
            scope=solo.scope,
            author=solo.author,
            valid_from=starts,
            valid_from_explicit=explicit,
            sources=[Source(type="manual", link=source_link, excerpt=claim[:EXCERPT_MAX], captured_at=now)],
            extraction_confidence=1.0,
        )
        item = Item(core=core, status=Status.CANDIDATE)
        for hit in solo.store.search(SearchQuery(text=claim, k=5, scopes={str(solo.scope)}), solo.reader):
            if hit.item.content_hash == item.content_hash:
                typer.echo(f"already present: {hit.item.core.id}")
                return 0
        secret = solo.store.get_meta().secret
        for key in [*author_keys(solo.author), None]:
            if solo.store.has_tombstone(keyed_hash(secret, item.content_hash, key)) is not None:
                typer.echo("blocked: this claim was forgotten and cannot be re-added by this author", err=True)
                return 2
        solo.store.put_candidate(item)
        approved = solo.store.approve(core.id, solo.author.person_id or solo.author.harvester_id)
        [result] = solo.store.insert(
            [approved.model_copy(update={"status": Status.ACTIVE})], actor=solo.author.person_id or "solo"
        )
        typer.echo(f"{result.outcome.value} {core.id}")
        return 0

    _with_solo(directory, body)


def _hit_dict(hit: Any) -> dict[str, Any]:
    item = hit.item
    return {
        "id": item.core.id,
        "score": round(hit.score, 4),
        "status": item.status.value,
        "kind": item.core.kind.value,
        "scope": str(item.core.scope),
        "project": item.core.project,
        "topics": item.core.topics,
        "claim": item.core.claim,
        "valid_from": item.core.valid_from.isoformat(),
        "valid_from_explicit": item.core.valid_from_explicit,
        "valid_to": item.valid_to.isoformat() if item.valid_to else None,
        "sources": [s.model_dump(mode="json") for s in item.core.sources],
    }


@app.command()
def search(
    text: str,
    k: Annotated[int, typer.Option(help="How many results")] = 5,
    as_of: Annotated[datetime | None, typer.Option(help="Show what was true on this date")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
    directory: DirOption = Path("."),
) -> None:
    """Search the knowledge base by keyword and meaning."""

    def body(solo: Solo) -> int:
        when = as_of.replace(tzinfo=UTC) if as_of and as_of.tzinfo is None else as_of
        hits = solo.store.search(SearchQuery(text=text, k=k, as_of=when), solo.reader)
        if as_json:
            typer.echo(json.dumps([_hit_dict(h) for h in hits], indent=2))
            return 0
        if not hits:
            typer.echo("no results")
            return 0
        for hit in hits:
            typer.echo(f"{hit.score:6.3f}  {hit.item.status.value:<10} {hit.item.core.id}  {hit.item.core.claim}")
        return 0

    _with_solo(directory, body)


@app.command()
def status(
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
    directory: DirOption = Path("."),
) -> None:
    """Show the store, the embedding model, item counts and where text leaves this machine."""

    def body(solo: Solo) -> int:
        meta = solo.store.get_meta()
        embed = solo.config.models.embed
        leaves = [] if embed.provider == "fake" else [f"claims are sent to {embed.base_url} for embedding"]
        audit = solo.store.query_audit()
        report = {
            "store": str(directory / solo.config.store.path),
            "embedding": {"model": meta.embedding_model, "dimension": meta.embedding_dimension},
            "counts": solo.store.counts_by_status(),
            "pending_candidates": len(solo.store.list_candidates(solo.reader.person_id)),
            "last_activity": audit[-1].time.isoformat() if audit else None,
            "text_leaves_machine": leaves,
        }
        if as_json:
            typer.echo(json.dumps(report, indent=2))
            return 0
        typer.echo(f"store: {report['store']}")
        typer.echo(f"embedding: {meta.embedding_model} ({meta.embedding_dimension} dims)")
        for status_name, count in report["counts"].items():  # type: ignore[union-attr]
            typer.echo(f"  {status_name}: {count}")
        typer.echo(f"pending candidates: {report['pending_candidates']}")
        typer.echo("text leaves this machine: " + ("; ".join(leaves) if leaves else "no"))
        return 0

    _with_solo(directory, body)


@app.command()
def forget(
    item_id: str,
    everyone: Annotated[bool, typer.Option("--everyone", help="Also block this claim for every author")] = False,
    directory: DirOption = Path("."),
) -> None:
    """Erase one item and block its author from re-adding it."""

    def body(solo: Solo) -> int:
        report = solo.store.forget(item_id, actor=solo.author.person_id or "solo", everyone=everyone)
        typer.echo(
            f"forgot {item_id}: {report.tombstones} tombstones, {report.unlinked} links removed, "
            f"restored {report.restored or 'nothing'}"
        )
        return 0

    _with_solo(directory, body)
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv sync && uv run pytest harvester -v && uv run kb --help && uv run hive --help && uv run mypy && uv run ruff check .`
Expected: 5 PASS; both commands print the same help. `uv sync` is needed once so the new console scripts are installed. If `test_kb_and_hive_scripts_are_registered` fails, the package was installed before the scripts were declared; rerun `uv sync --reinstall-package hivewise-harvester`.

- [ ] **Step 5: Commit**

```bash
git add adapters/sqlite/hivewise_sqlite/store.py harvester
git commit -m "feat(cli): kb init, add, search, status and forget for solo mode

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
```

---

### Task 12: Eval harness v0 with the 20-item seed fixture

**Files:**
- Create: `evals/hivewise_evals/seed/items.jsonl`, `evals/hivewise_evals/seed/queries.jsonl`, `evals/hivewise_evals/recall.py`, `evals/hivewise_evals/__main__.py`, `evals/tests/test_recall.py`
- Modify: `evals/pyproject.toml` (include the seed files in the wheel), `README.md` (status line)

**Interfaces:**
- Consumes: `MemoryStore`, `SqliteStore`, `FakeEmbedder`, `SearchQuery`, `Reader`, schema.
- Produces, in `hivewise_evals.recall`: `SEED_DIR: Path`; `class SeedItem(BaseModel)`: `claim: str`, `kind: Kind`, `topics: list[str]`, `project: str | None`; `class SeedQuery(BaseModel)`: `query: str`, `expect_claim: str`; `load_seed(directory: Path = SEED_DIR) -> tuple[list[SeedItem], list[SeedQuery]]`; `seed_store(store: Store, items: Sequence[SeedItem]) -> dict[str, str]` mapping claim to item id; `recall_at_k(store: Store, queries: Sequence[SeedQuery], ids_by_claim: Mapping[str, str], k: int = 5) -> float`; `run(adapter: Literal["memory", "sqlite"], k: int = 5) -> dict[str, object]` returning `{"adapter", "k", "n", "recall"}`.
- `python -m hivewise_evals --threshold 1.0 [--k 5] [--adapter memory|sqlite|both]` prints one JSON line per adapter and exits 1 when any recall is below the threshold. CI runs it with `--threshold 1.0`, which is the M1 exit gate.

- [ ] **Step 1: Write the seed fixture**

`evals/hivewise_evals/seed/items.jsonl` (20 lines):

```jsonl
{"claim": "The production database runs PostgreSQL 16 in the eu-west-1 region.", "kind": "fact", "topics": ["database", "infrastructure"], "project": null}
{"claim": "Pull requests need one approving review from a code owner before merge.", "kind": "how-to", "topics": ["process", "review"], "project": null}
{"claim": "The on-call rotation hands over every Monday at 10:00 UTC.", "kind": "fact", "topics": ["on-call"], "project": null}
{"claim": "Customer data exports are encrypted with the tenant's own key.", "kind": "fact", "topics": ["security", "exports"], "project": null}
{"claim": "The billing service retries failed card charges after one, three and seven days.", "kind": "fact", "topics": ["billing"], "project": "git@github.com:acme/billing"}
{"claim": "Feature branches are deleted automatically thirty days after merge.", "kind": "fact", "topics": ["git", "process"], "project": null}
{"claim": "The mobile app supports the two most recent major iOS versions.", "kind": "decision", "topics": ["mobile", "support"], "project": "git@github.com:acme/mobile"}
{"claim": "Staging mirrors production data with personal fields replaced by synthetic values.", "kind": "fact", "topics": ["staging", "privacy"], "project": null}
{"claim": "The search service indexes new documents within five minutes of upload.", "kind": "fact", "topics": ["search", "sla"], "project": "git@github.com:acme/search"}
{"claim": "Alerts below severity two are batched into a daily digest.", "kind": "decision", "topics": ["alerts"], "project": null}
{"claim": "The design system package is published to the internal registry on every tagged release.", "kind": "how-to", "topics": ["design-system", "release"], "project": "git@github.com:acme/design-system"}
{"claim": "API keys expire after ninety days and must be rotated by the owning team.", "kind": "fact", "topics": ["security", "api"], "project": null}
{"claim": "Each team owns a cost budget reviewed at the start of every quarter.", "kind": "decision", "topics": ["finance", "cost"], "project": null}
{"claim": "The data warehouse refreshes dashboards at 06:00 UTC daily.", "kind": "fact", "topics": ["data", "dashboards"], "project": null}
{"claim": "Incident commanders are drawn from the senior engineer pool.", "kind": "decision", "topics": ["incidents"], "project": null}
{"claim": "The web client bundles are capped at 250 kilobytes gzipped per route.", "kind": "decision", "topics": ["web", "performance"], "project": "git@github.com:acme/web"}
{"claim": "Vendor contracts above fifty thousand dollars need legal review.", "kind": "fact", "topics": ["legal", "procurement"], "project": null}
{"claim": "The recommendation model is retrained every Sunday on the previous week's events.", "kind": "fact", "topics": ["ml", "recommendations"], "project": null}
{"claim": "Support escalations to engineering go through the triage channel, never direct messages.", "kind": "how-to", "topics": ["support", "process"], "project": null}
{"claim": "Database migrations run in a separate deploy step before application pods roll.", "kind": "how-to", "topics": ["database", "deploys"], "project": null}
```

`evals/hivewise_evals/seed/queries.jsonl` has one line per item, in the same order, each of the form `{"query": "<the claim>", "expect_claim": "<the claim>"}`. Generate it rather than typing it:

```bash
uv run python -c "
import json, pathlib
p = pathlib.Path('evals/hivewise_evals/seed')
lines = [json.loads(l) for l in (p/'items.jsonl').read_text().splitlines() if l.strip()]
(p/'queries.jsonl').write_text(''.join(json.dumps({'query': x['claim'], 'expect_claim': x['claim']}) + '\n' for x in lines))
print(len(lines))
"
```

Expected output: `20`.

- [ ] **Step 2: Write the failing tests**

`evals/tests/test_recall.py`:

```python
import subprocess
import sys

from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_evals.recall import load_seed, recall_at_k, run, seed_store
from hivewise_sqlite.store import SqliteStore


def test_seed_has_twenty_items_and_matching_queries() -> None:
    items, queries = load_seed()
    assert len(items) == 20 and len(queries) == 20
    assert {q.expect_claim for q in queries} == {i.claim for i in items}
    assert len({i.claim for i in items}) == 20


def test_recall_at_5_is_one_on_both_adapters() -> None:
    items, queries = load_seed()
    for store in (MemoryStore(FakeEmbedder(64)), SqliteStore(":memory:", FakeEmbedder(64))):
        ids = seed_store(store, items)
        assert len(ids) == 20
        assert recall_at_k(store, queries, ids, k=5) == 1.0
    assert run("sqlite")["recall"] == 1.0 and run("memory")["n"] == 20


def test_module_exit_codes() -> None:
    ok = subprocess.run([sys.executable, "-m", "hivewise_evals", "--threshold", "1.0"], capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert '"adapter": "sqlite"' in ok.stdout and '"adapter": "memory"' in ok.stdout
    bad = subprocess.run([sys.executable, "-m", "hivewise_evals", "--threshold", "1.5"], capture_output=True, text=True)
    assert bad.returncode == 1
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `uv run pytest evals -v`
Expected: FAIL at collection with `ModuleNotFoundError: No module named 'hivewise_evals.recall'`.

- [ ] **Step 4: Write the harness**

`evals/hivewise_evals/recall.py`:

```python
"""Seed fixture loading and recall@k over any Store."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.schema import Approval, Author, Item, Kind, Scope, SignedCore, Source, Status, new_item_id
from hivewise_core.store import Reader, SearchQuery, Store
from hivewise_sqlite.store import SqliteStore

SEED_DIR = Path(__file__).parent / "seed"
_T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
_AUTHOR = Author(person_id="seed", display_name="Seed", harvester_id="evals")
_READER = Reader(person_id="seed", scopes=None)


class SeedItem(BaseModel):
    claim: str
    kind: Kind
    topics: list[str]
    project: str | None


class SeedQuery(BaseModel):
    query: str
    expect_claim: str


def _lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def load_seed(directory: Path = SEED_DIR) -> tuple[list[SeedItem], list[SeedQuery]]:
    items = [SeedItem.model_validate(row) for row in _lines(directory / "items.jsonl")]
    queries = [SeedQuery.model_validate(row) for row in _lines(directory / "queries.jsonl")]
    return items, queries


def seed_store(store: Store, items: Sequence[SeedItem]) -> dict[str, str]:
    built: list[Item] = []
    for seed in items:
        core = SignedCore(
            id=new_item_id(),
            kind=seed.kind,
            claim=seed.claim,
            topics=seed.topics,
            project=seed.project,
            scope=Scope(kind="team", id="platform"),
            author=_AUTHOR,
            valid_from=_T0,
            valid_from_explicit=False,
            sources=[Source(type="seed", link="seed://items.jsonl", excerpt=None, captured_at=_T0)],
            extraction_confidence=1.0,
            approval=Approval(approver="seed", approved_at=_T0),
        )
        built.append(Item(core=core, status=Status.ACTIVE))
    store.insert(built, actor="evals")
    return {item.core.claim: item.core.id for item in built}


def recall_at_k(store: Store, queries: Sequence[SeedQuery], ids_by_claim: Mapping[str, str], k: int = 5) -> float:
    if not queries:
        return 0.0
    found = 0
    for query in queries:
        hits = store.search(SearchQuery(text=query.query, k=k), _READER)
        if ids_by_claim[query.expect_claim] in {h.item.core.id for h in hits}:
            found += 1
    return found / len(queries)


def run(adapter: Literal["memory", "sqlite"], k: int = 5) -> dict[str, object]:
    items, queries = load_seed()
    embedder = FakeEmbedder(64)
    store: Store = MemoryStore(embedder) if adapter == "memory" else SqliteStore(":memory:", embedder)
    ids = seed_store(store, items)
    return {"adapter": adapter, "k": k, "n": len(queries), "recall": recall_at_k(store, queries, ids, k=k)}
```

`evals/hivewise_evals/__main__.py`:

```python
"""python -m hivewise_evals: the M1 recall gate."""

from __future__ import annotations

import argparse
import json
import sys

from hivewise_evals.recall import run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hivewise_evals")
    parser.add_argument("--threshold", type=float, default=1.0)
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--adapter", choices=["memory", "sqlite", "both"], default="both")
    args = parser.parse_args(argv)
    adapters = ["memory", "sqlite"] if args.adapter == "both" else [args.adapter]
    worst = 1.0
    for adapter in adapters:
        result = run(adapter, k=args.k)  # type: ignore[arg-type]
        print(json.dumps(result))
        worst = min(worst, float(result["recall"]))  # type: ignore[arg-type]
    if worst < args.threshold:
        print(f"recall {worst:.3f} is below threshold {args.threshold:.3f}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

In `evals/pyproject.toml`, under `[tool.hatch.build.targets.wheel]`, add `include = ["hivewise_evals/**/*.py", "hivewise_evals/seed/*.jsonl"]`.

Replace the status line in `README.md` with: `Status: M1 Core complete when CI is green, including the recall gate. Next: M2 Solo loop.`

- [ ] **Step 5: Run everything, including the CI gate locally**

Run: `uv run pytest && uv run python -m hivewise_evals --threshold 1.0 && uv run mypy && uv run ruff check . && uv run ruff format --check .`
Expected: all tests pass; the eval prints two JSON lines with `"recall": 1.0` and exits 0; mypy and ruff clean. Push and confirm the GitHub Actions run is green: that is the M1 exit.

- [ ] **Step 6: Commit**

```bash
git add evals README.md
git commit -m "feat(evals): seed fixture and recall@5 gate for M1

Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>"
git push
```

---

## Self-review

**Spec coverage.** Every M1 bullet in the spec's Milestones section maps to a task: item schema with signed and managed fields (Task 2), supporting records (Task 3 for the M1 subset: AuditEvent, Tombstone, ConnectorState, KBMeta; Person, KeyRecord, TokenRecord, Dispute, Notice, Vote and SourceAuthority arrive with the M3 features that use them), store interface (Task 3), contract suite (Tasks 4 to 7), SQLite adapter (Tasks 9 and 10), model layer with a deterministic fake provider (Tasks 3 and 8), minimal CLI (Task 11), eval harness with a 20-item seed fixture (Task 12). The M1 exit criteria are each a test: contract suite green on SQLite (Task 10), insert, merge, get, search and forget round-trip offline (Tasks 4, 6, 7 run on SQLite in Task 10), JSON Schema emitted (Task 2), recall@5 of 1.0 on the seed fixture (Task 12). Pieces of the "Store adapter interface" that M1 leaves out are named in Task 3's protocol docstring and the File Structure note, so nothing is silently dropped.

**Placeholder scan.** No "TBD", "TODO", "similar to Task N" or "add validation" remain. Every code step shows the code. The one generated file, `queries.jsonl`, has its generator command and expected output in Task 12.

**Type consistency.** Names used across tasks: `Store`, `Reader`, `SearchQuery`, `SearchHit`, `HistoryEntry`, `InsertResult`, `InsertOutcome`, `ErasureReport`, `Capabilities`, `Clock` (Task 3) are what Tasks 4 to 12 import. `insert(items, *, actor)` and `merge(target_id, item_id, sources, corroborator, *, author, content_hash, signer_key_id=None, actor)` have the same signature in the protocol, the memory store, the SQLite store and the contract tests. `update_state(valid_to="clear")` is spelled the same in Task 5's protocol, both stores and the tests. `FakeEmbedder(dimension=64)` and `model_id = "fake-hash-v1"` appear identically in Tasks 3, 8, 11 and 12. `Item.replace` is added in Task 5 and used from Task 5 onward only.

**Review Focus.** Each line in the Review Focus section has a pinning test: content-hash normalisation in `test_normalise_claim_collapses_case_whitespace_and_trailing_punctuation` and `test_content_hash_depends_on_scope` (Task 2); scope isolation in `test_get_respects_reader_scopes`, `test_search_respects_reader_scopes_even_on_exact_match` and `test_history_and_get_hide_unreadable_link_ends` (Tasks 4 and 5, run on SQLite in Task 10); resend and conflict in `test_insert_resend_is_noop_and_changed_core_is_rejected` (Task 4); embedder mismatch in `test_ensure_meta_creates_then_verifies` (Task 9); erasure traces and per-author tombstones in `test_forget_removes_every_trace_and_tombstones_the_author` (Task 7, run on SQLite in Task 10) and end to end in `test_init_add_search_status_forget_round_trip` (Task 11).

## Execution handoff

Plan complete. Review it, then pick an execution approach:

- **Subagent-driven.** A fresh subagent implements each task and a fresh reviewer checks it before the next starts, then a whole-branch review at the end.
- **Native.** One session implements every task, then a single fresh reviewer checks the whole branch.

Recommendation: subagent-driven. Tasks 3 to 7 fix the `Store` interface that Tasks 10 to 12 depend on, so a reviewer at each boundary catches a drifted signature before three more tasks build on it, and there is no production user yet, so the cost of a per-task review is the only cost.
