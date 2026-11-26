import contextlib
import hashlib
import hmac
import random
import signal
import sqlite3
import stat
from array import array
from collections.abc import Iterator
from pathlib import Path
from types import FrameType

import pytest

from hivewise_core.errors import StoreError
from hivewise_core.testing.portability import SYNTHETIC_SECRET
from hivewise_git.index import INDEX_FAILED, VectorIndex, claim_tag
from hivewise_git.testing import _corrupt_page

SECRET = SYNTHETIC_SECRET
MODEL = "test-model"
DIMENSION = 4


def _tag(claim: str) -> str:
    __tracebackhide__ = True
    return claim_tag(SECRET, claim)


def _index(path: Path, *, model_id: str = MODEL, dimension: int = DIMENSION) -> VectorIndex:
    return VectorIndex(path, model_id=model_id, dimension=dimension)


class _Deadline(Exception):
    pass


def _alarm(signum: int, frame: FrameType | None) -> None:
    raise _Deadline


@contextlib.contextmanager
def _deadline(seconds: float) -> Iterator[None]:
    """Fail, instead of hang, when the body outlives `seconds`."""
    previous = signal.signal(signal.SIGALRM, _alarm)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def test_vectors_round_trip_exactly(tmp_path: Path) -> None:
    path = tmp_path / "vectors.sqlite"
    v = [0.1, 1 / 3, -2.5e-300, 1e300]
    index = _index(path)
    index.replace({"a": (_tag("x"), v)}, keep=["a"])
    index.close()
    index.close()  # a second close does nothing

    reopened = _index(path)
    assert reopened.load({"a": _tag("x")}) == {"a": v}
    assert reopened.load({"a": _tag("other")}) == {}
    assert reopened.load({"b": _tag("x")}) == {}
    reopened.close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_replace_drops_what_is_not_kept(tmp_path: Path) -> None:
    index = _index(tmp_path / "vectors.sqlite")
    index.replace(
        {"a": (_tag("claim a"), [1.0, 0, 0, 0]), "b": (_tag("claim b"), [0, 1.0, 0, 0])},
        keep=["a", "b"],
    )
    index.replace({"c": (_tag("claim c"), [0, 0, 1.0, 0])}, keep=["a", "c"])
    tags = {"a": _tag("claim a"), "b": _tag("claim b"), "c": _tag("claim c")}
    assert index.load(tags) == {"a": [1.0, 0, 0, 0], "c": [0, 0, 1.0, 0]}
    index.close()


def _stores_again(path: Path, *, model_id: str = MODEL, dimension: int = DIMENSION) -> None:
    __tracebackhide__ = True
    index = _index(path, model_id=model_id, dimension=dimension)
    assert index.load({"a": _tag("x")}) == {}
    vector = [0.5] * dimension
    index.replace({"a": (_tag("x"), vector)}, keep=["a"])
    index.close()
    reopened = _index(path, model_id=model_id, dimension=dimension)
    assert reopened.load({"a": _tag("x")}) == {"a": vector}
    reopened.close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_another_model_or_a_broken_file_starts_empty(tmp_path: Path) -> None:
    path = tmp_path / "vectors.sqlite"
    first = _index(path)
    first.replace({"a": (_tag("x"), [1.0, 2.0, 3.0, 4.0])}, keep=["a"])
    first.close()
    _stores_again(path, dimension=DIMENSION + 1)

    path = tmp_path / "model.sqlite"
    first = _index(path)
    first.replace({"a": (_tag("x"), [1.0, 2.0, 3.0, 4.0])}, keep=["a"])
    first.close()
    _stores_again(path, model_id="another-model")

    noise = tmp_path / "noise.sqlite"
    noise.write_bytes(random.Random(6).randbytes(4096))
    _stores_again(noise)

    empty = tmp_path / "empty.sqlite"
    empty.write_bytes(b"")
    _stores_again(empty)

    foreign = tmp_path / "foreign.sqlite"
    other = sqlite3.connect(foreign)
    other.execute("CREATE TABLE something (x)")
    other.commit()
    other.close()
    _stores_again(foreign)

    shaped = tmp_path / "shape.sqlite"
    other = sqlite3.connect(shaped)
    other.execute("CREATE TABLE meta (k)")
    other.execute("CREATE TABLE vectors (x)")
    other.commit()
    other.close()
    _stores_again(shaped)

    # The right meta, but a vectors table with no key an upsert could name.
    keyless = tmp_path / "keyless.sqlite"
    other = sqlite3.connect(keyless)
    other.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    other.execute("CREATE TABLE vectors (id TEXT, tag TEXT, vector BLOB)")
    other.executemany(
        "INSERT INTO meta VALUES (?, ?)",
        [("format", "hivewise-vector-v1"), ("model_id", MODEL), ("dimension", str(DIMENSION))],
    )
    other.commit()
    other.close()
    _stores_again(keyless)

    # A file that opens, but whose vectors table has a corrupt page: load finds it.
    corrupt = tmp_path / "corrupt.sqlite"
    first = _index(corrupt)
    ids = [f"id{n}" for n in range(500)]
    first.replace({i: (_tag(i), [1.0, 2.0, 3.0, 4.0]) for i in ids}, keep=ids)
    first.close()
    other = sqlite3.connect(corrupt)
    root = other.execute("SELECT rootpage FROM sqlite_master WHERE name = 'vectors'").fetchone()[0]
    size = other.execute("PRAGMA page_size").fetchone()[0]
    other.close()
    data = bytearray(corrupt.read_bytes())
    data[(root - 1) * size : root * size] = b"\xff" * size
    corrupt.write_bytes(bytes(data))
    _stores_again(corrupt)


def test_a_load_that_may_not_rebuild_leaves_a_corrupt_file(tmp_path: Path) -> None:
    # ruling T8-1: a load under the store's shared lock writes nothing
    path = tmp_path / "vectors.sqlite"
    index = _index(path)
    ids = [f"id{n}" for n in range(500)]
    tags = {i: _tag(i) for i in ids}
    index.replace({i: (tags[i], [1.0, 2.0, 3.0, 4.0]) for i in ids}, keep=ids)
    assert len(index.load(tags, rebuild=False)) == 500  # control: a sound file answers
    _corrupt_page(path)
    kept, inode = path.read_bytes(), path.stat().st_ino
    assert index.load(tags, rebuild=False) == {}
    assert (path.read_bytes(), path.stat().st_ino) == (kept, inode)
    assert index.load(tags) == {}  # control: a load that may rebuild finds it corrupt too
    assert path.read_bytes() != kept  # and rebuilds it
    index.replace({"a": (_tag("x"), [0.5] * DIMENSION)}, keep=["a"])
    assert index.load({"a": _tag("x")}) == {"a": [0.5] * DIMENSION}
    index.close()


def test_a_reader_sees_another_connections_rebuild(tmp_path: Path) -> None:
    # the parked carry: a rebuild unlinks the file and makes a new one at the path, so a
    # connection kept on the old file reads a file no one writes any more
    path = tmp_path / "vectors.sqlite"
    tag1, tag2 = _tag("claim one"), _tag("claim two")
    v1, v2 = [1.0, 2.0, 3.0, 4.0], [-4.0, 0.5, 0.25, 8.0]
    a, b = _index(path), _index(path)
    rows = {"i1": (tag1, v1)}
    a.replace(rows, keep={"i1"})
    assert b.load({"i1": tag1}) == {"i1": v1}  # control: both connections read one file
    _corrupt_page(path)
    a.rebuild()
    a.replace(rows, keep={"i1"})
    assert b.load({"i1": tag1}, rebuild=False) == {"i1": v1}  # b reopened the new file
    b.replace({"i2": (tag2, v2)}, keep={"i1", "i2"})
    assert a.load({"i1": tag1, "i2": tag2}) == {"i1": v1, "i2": v2}  # and writes there

    path.unlink()
    tags = {"i1": tag1, "i2": tag2}
    assert b.load(tags, rebuild=False) == {}
    assert not path.exists()  # a load that may not rebuild makes nothing
    assert b.load(tags) == {}
    assert path.exists()  # a load that may: the file is made as an open makes it
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    b.replace(rows, keep={"i1"})
    assert a.load(tags) == {"i1": v1}  # a follows b's new file too

    # A new file at the path that this index cannot use: a load that may not rebuild leaves
    # it as it is (ruling T8-1), and one that may rebuilds it.
    noise = tmp_path / "noise"
    noise.write_bytes(random.Random(7).randbytes(4096))
    noise.replace(path)
    kept, inode = path.read_bytes(), path.stat().st_ino
    assert b.load(tags, rebuild=False) == {}
    assert (path.read_bytes(), path.stat().st_ino) == (kept, inode)
    assert b.load(tags) == {}
    assert path.read_bytes() != kept  # control: it was unusable, and is made anew
    a.close()
    b.close()


def test_a_dropped_row_leaves_no_bytes(tmp_path: Path) -> None:
    path = tmp_path / "vectors.sqlite"
    v = [1.0000000000000002, -7.123456789e-123, 6.02214076e23, 2.718281828459045]
    index = _index(path)
    index.replace(
        {"a": (_tag("claim a"), v), "b": (_tag("claim b"), [0.0, 1.0, 0.0, 0.0])},
        keep=["a", "b"],
    )
    index.close()
    data = path.read_bytes()
    found = _tag("claim a").encode() in data and array("d", v).tobytes() in data
    assert found

    index = _index(path)
    index.replace({}, keep=["b"])
    index.close()
    data = path.read_bytes()
    left = _tag("claim a").encode() in data or array("d", v).tobytes() in data
    assert not left

    # The probe finds the secret where SQLite does store it: a control file keyed by it.
    control = tmp_path / "control.sqlite"
    planted = _index(control)
    planted.replace({SECRET: (_tag("claim c"), [0.0, 0.0, 1.0, 0.0])}, keep=[SECRET])
    planted.close()
    found = SECRET.encode() in control.read_bytes()
    assert found
    held = SECRET.encode() in path.read_bytes()
    assert not held


def test_a_locked_file_is_a_fixed_phrase(tmp_path: Path) -> None:
    path = tmp_path / "vectors.sqlite"
    index = _index(path)
    index.replace({"a": (_tag("claim a"), [1.0, 0, 0, 0])}, keep=["a"])
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    try:
        with _deadline(30), pytest.raises(StoreError) as caught:
            index.replace({"b": (_tag("claim b"), [0, 1.0, 0, 0])}, keep=["a", "b"])
    finally:
        other.execute("ROLLBACK")
        other.close()
    assert str(caught.value) == INDEX_FAILED
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert index.load({"a": _tag("claim a"), "b": _tag("claim b")}) == {"a": [1.0, 0, 0, 0]}
    index.close()


def test_a_vector_of_another_length_is_a_fixed_phrase(tmp_path: Path) -> None:
    index = _index(tmp_path / "vectors.sqlite")
    index.replace({"a": (_tag("claim a"), [1.0, 0, 0, 0])}, keep=["a"])
    with pytest.raises(StoreError) as caught:
        index.replace(
            {"a": (_tag("claim a2"), [2.0, 0, 0, 0]), "b": (_tag("claim b"), [1.0, 0, 0])},
            keep=["a", "b"],
        )
    assert str(caught.value) == INDEX_FAILED
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    tags = {"a": _tag("claim a"), "b": _tag("claim b")}
    assert index.load(tags) == {"a": [1.0, 0, 0, 0]}
    index.close()


def test_an_index_that_cannot_open_is_a_fixed_phrase(tmp_path: Path) -> None:
    with pytest.raises(StoreError) as caught:
        _index(tmp_path / "missing" / "vectors.sqlite")
    assert str(caught.value) == INDEX_FAILED
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_claim_tag_is_keyed() -> None:
    tag = _tag("claim a")
    assert len(tag) == 64
    assert set(tag) <= set("0123456789abcdef")
    keyed = hmac.new(SECRET.encode(), b"hivewise-vector-v1\nclaim a", hashlib.sha256)
    assert tag == keyed.hexdigest()
    assert claim_tag("cd" * 32, "claim a") != tag
    assert _tag("claim b") != tag
    assert tag != hashlib.sha256(b"claim a").hexdigest()
    lone = _tag("a lone " + chr(0xD800))
    assert len(lone) == 64
    assert lone != _tag("a lone ")
