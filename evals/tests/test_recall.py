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
    ok = subprocess.run(
        [sys.executable, "-m", "hivewise_evals", "--threshold", "1.0"],
        capture_output=True,
        text=True,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert '"adapter": "sqlite"' in ok.stdout and '"adapter": "memory"' in ok.stdout
    bad = subprocess.run(
        [sys.executable, "-m", "hivewise_evals", "--threshold", "1.5"],
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 1
