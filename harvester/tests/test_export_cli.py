"""`kb export` (user decision U-1): an operator archive of the whole local store, and, with
--secret-out, the KB secret alone in a separate owner-only file; neither printed."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import NoReturn

import pytest
from typer.testing import CliRunner

from hivewise_harvester.cli import app, export_cmd
from hivewise_harvester.solo import open_solo

runner = CliRunner()


def run(*args: str) -> tuple[int, str]:
    result = runner.invoke(app, list(args))
    return result.exit_code, result.output


def _init(directory: Path) -> str:
    code, out = run("init", "--dir", str(directory))
    assert code == 0, out
    return str(directory)


def _added(claim: str, d: str) -> str:
    code, out = run("add", claim, "--dir", d)
    assert code == 0 and out.startswith("added "), out
    return out.split()[1]


def _secret_file(path: Path) -> str:
    """The secret file's text, once it is shown to be one secret and a newline."""
    __tracebackhide__ = True
    text = path.read_text()
    shaped = re.fullmatch(r"[0-9a-f]{64}\n", text) is not None
    assert shaped
    return text


def _tree_bytes(root: Path) -> bytes:
    return b"".join(path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file())


def test_export_writes_an_archive_and_the_secret_apart(tmp_path: Path) -> None:
    d = _init(tmp_path / "kb")
    _added("Deploys happen on Tuesday.", d)
    archive, secret_out = tmp_path / "a", tmp_path / "s"
    code, out = run("export", "--out", str(archive), "--secret-out", str(secret_out), "--dir", d)
    assert code == 0, out
    assert out.splitlines()[0].startswith("exported 1 items and ")
    assert stat.S_IMODE(secret_out.stat().st_mode) == 0o600
    secret = _secret_file(secret_out).strip()
    leaked = secret in out
    assert not leaked
    held = _tree_bytes(archive)
    leaked_in_archive = secret.encode() in held
    assert not leaked_in_archive
    # Positive control: the probe reads the archive's files, which hold the claim.
    assert json.dumps("Deploys happen on Tuesday.").encode() in held


def test_export_refuses_a_secret_file_inside_the_archive_or_one_that_exists(
    tmp_path: Path,
) -> None:
    d = _init(tmp_path / "kb")
    _added("Deploys happen on Tuesday.", d)
    archive = tmp_path / "a"
    code, out = run("export", "--out", str(archive), "--secret-out", str(archive / "s"), "--dir", d)
    assert (code, len(out.splitlines())) == (2, 1), out
    assert not archive.exists()
    existing = tmp_path / "s"
    existing.write_text("kept\n")
    code, out = run("export", "--out", str(archive), "--secret-out", str(existing), "--dir", d)
    assert (code, len(out.splitlines())) == (2, 1), out
    assert existing.read_text() == "kept\n"
    assert not archive.exists()
    # A dangling symlink exists too: neither it nor where it points is touched.
    link, pointed = tmp_path / "link", tmp_path / "pointed"
    link.symlink_to(pointed)
    code, out = run("export", "--out", str(archive), "--secret-out", str(link), "--dir", d)
    assert (code, len(out.splitlines())) == (2, 1), out
    assert (link.is_symlink(), link.readlink(), pointed.exists()) == (True, pointed, False)
    assert not archive.exists()
    code, out = run(
        "export", "--out", str(archive), "--secret-out", str(tmp_path / "gone" / "s"), "--dir", d
    )
    assert (code, out) == (2, "--secret-out's parent directory does not exist\n")
    assert not archive.exists()


def _set_admin(directory: Path, *, admin: bool) -> None:
    solo = open_solo(directory)
    try:
        person = solo.store.get_person(solo.person_id)
        assert person is not None
        solo.store.put_person(person.replace(admin=admin), actor="t")
    finally:
        solo.store.close()


def test_a_secret_file_that_cannot_be_created_leaves_no_archive(tmp_path: Path) -> None:
    d = _init(tmp_path / "kb")
    _added("Deploys happen on Tuesday.", d)
    archive, locked = tmp_path / "a", tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        code, out = run(
            "export", "--out", str(archive), "--secret-out", str(locked / "s"), "--dir", d
        )
        assert not (locked / "s").exists()
    finally:
        locked.chmod(0o700)
    assert code == 1, out
    assert "exported" not in out
    assert not archive.exists()


def test_a_refused_export_leaves_no_secret_file(tmp_path: Path) -> None:
    d = _init(tmp_path / "kb")
    _added("Deploys happen on Tuesday.", d)
    _set_admin(tmp_path / "kb", admin=False)
    archive, secret_out = tmp_path / "a", tmp_path / "s"
    code, out = run("export", "--out", str(archive), "--secret-out", str(secret_out), "--dir", d)
    assert (code, out) == (1, "not allowed: only an admin exports a whole store\n")
    assert not secret_out.exists()
    assert not archive.exists()


def _failed_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, swap: bool) -> Path:
    """`kb export --secret-out tmp_path/secret` whose archive write fails with an OSError, and
    with `swap`, first replaces the reserved secret file with another file at the same path."""
    d = _init(tmp_path / "kb")
    _added("Deploys happen on Tuesday.", d)
    secret_out = tmp_path / "secret"
    reserved: list[bool] = []

    def failing_write(*args: object, **kwargs: object) -> NoReturn:
        reserved.append(secret_out.is_file())
        if swap:
            sibling = tmp_path / "secret.new"
            sibling.write_text("someone else's")
            os.replace(sibling, secret_out)
        raise OSError("the archive write failed")

    monkeypatch.setattr(export_cmd, "export_store", failing_write)
    archive = tmp_path / "a"
    code, out = run("export", "--out", str(archive), "--secret-out", str(secret_out), "--dir", d)
    assert (code, out) == (1, "kb export: the archive was not written (OSError)\n")
    # The secret file was reserved before the write that failed.
    assert reserved == [True]
    return secret_out


def test_a_failed_export_leaves_a_file_swapped_in_at_secret_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_out = _failed_export(tmp_path, monkeypatch, swap=True)
    assert secret_out.read_text() == "someone else's"


def test_a_failed_export_removes_the_secret_file_it_reserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_out = _failed_export(tmp_path, monkeypatch, swap=False)
    assert not secret_out.exists()


def test_export_prints_no_claim(tmp_path: Path) -> None:
    d = _init(tmp_path / "kb")
    _added("Zebulon deploys on Tuesday.", d)
    # Positive control: the claim is in the store, and kb search prints it.
    code, out = run("search", "Zebulon", "--dir", d)
    assert code == 0 and "Zebulon" in out, out
    outputs = []
    for name, extra in (("a", ()), ("b", ("--json",))):
        code, out = run(
            "export",
            "--out",
            str(tmp_path / name),
            "--secret-out",
            str(tmp_path / f"{name}.secret"),
            *extra,
            "--dir",
            d,
        )
        assert code == 0, out
        outputs.append(out)
    leaked = any("Zebulon" in out for out in outputs)
    assert not leaked
    report = json.loads(outputs[1].splitlines()[0])
    assert (report["items"], report["path"]) == (1, str(tmp_path / "b"))


def test_export_into_a_missing_directory_says_so(tmp_path: Path) -> None:
    d = _init(tmp_path / "kb")
    code, out = run("export", "--out", str(tmp_path / "missing" / "a"), "--dir", d)
    assert (code, out) == (2, "--out's parent directory does not exist\n")


def test_export_plain_writes_what_the_runner_reads(tmp_path: Path) -> None:
    d = _init(tmp_path / "kb")
    claim = "Deploys happen on Tuesday."
    item_id = _added(claim, d)
    plain = tmp_path / "plain"
    code, out = run("export", "--plain", "--out", str(plain), "--dir", d)
    assert code == 0, out
    assert out.splitlines()[0].startswith("wrote 1 items of 1 scopes to "), out
    # Positive control: the probe reads the export's files, which hold the claim.
    shown = claim.encode() in _tree_bytes(plain)
    assert shown
    leaked = claim in out
    assert not leaked
    code, out = run("export", "--plain", "--out", str(plain), "--dir", d)
    assert code == 0, out
    assert out.splitlines()[0].startswith("unchanged: "), out
    code, out = run("export", "--plain", "--out", str(plain), "--json", "--dir", d)
    assert code == 0, out
    report = json.loads(out.splitlines()[0])
    assert (report["path"], report["changed"], sum(report["scopes"].values())) == (
        str(plain),
        False,
        1,
    )
    code, out = run("forget", item_id, "--dir", d)
    assert code == 0, out
    code, out = run("export", "--plain", "--out", str(plain), "--dir", d)
    assert code == 0, out
    assert out.splitlines()[0].startswith("wrote 0 items of 0 scopes to "), out
    left = claim.encode() in _tree_bytes(plain)
    assert not left
    secret_out = tmp_path / "s"
    code, out = run(
        "export",
        "--plain",
        "--out",
        str(tmp_path / "p2"),
        "--secret-out",
        str(secret_out),
        "--dir",
        d,
    )
    assert code == 2, out
    assert not (tmp_path / "p2").exists() and not secret_out.exists()


def test_export_plain_refuses_a_scope_that_is_not_a_scope(tmp_path: Path) -> None:
    d = _init(tmp_path / "kb")
    _added("Deploys happen on Tuesday.", d)
    plain = tmp_path / "plain"
    code, out = run("export", "--plain", "--out", str(plain), "--scope", "nowhere", "--dir", d)
    assert (code, out) == (2, "--scope is not a scope\n")
    assert not plain.exists()
    # A scope is for the plain-file export alone: the operator archive holds every scope.
    code, out = run("export", "--out", str(plain), "--scope", "person:solo", "--dir", d)
    assert (code, out) == (2, "--scope needs --plain\n")
    assert not plain.exists()
