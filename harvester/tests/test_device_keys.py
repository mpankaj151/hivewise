import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hivewise_core.config import CONFIG_FILENAME, default_config_toml
from hivewise_core.errors import ConfigError
from hivewise_core.keys import (
    generate_private_key,
    key_id_for,
    load_private_key_pem,
    private_key_pem,
    public_key_text,
)
from hivewise_harvester.cli import app
from hivewise_harvester.keys import (
    DEVICE_KEY_FILENAME,
    ENROLMENT_FILE,
    ensure_device_key,
    is_enrolled,
    record_enrolment,
)
from hivewise_harvester.solo import Solo, open_solo, rewrite_solo_identity

runner = CliRunner()


def _solo(directory: Path, *, replace: tuple[str, str] | None = None) -> Solo:
    """A kb.toml and store in `directory` with no device key yet, as before `kb init` made one."""
    text = default_config_toml()
    if replace is not None:
        assert replace[0] in text
        text = text.replace(*replace)
    (directory / CONFIG_FILENAME).write_text(text)
    return open_solo(directory)


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def _put_key_events(solo: Solo) -> int:
    return sum(1 for event in solo.store.query_audit() if event.action == "put_key")


def test_ensure_device_key_creates_0600_file_enrols_once_and_reloads(tmp_path: Path) -> None:
    solo = _solo(tmp_path, replace=('device_label = "kb-cli"', 'device_label = "work-laptop"'))
    path = tmp_path / DEVICE_KEY_FILENAME
    assert not path.exists() and solo.store.list_keys("solo") == []
    before = datetime.now(UTC)
    key, record = ensure_device_key(solo)
    after = datetime.now(UTC)
    assert _mode(path) == 0o600
    assert public_key_text(load_private_key_pem(path.read_bytes())) == public_key_text(key)
    assert record.public_key == public_key_text(key)
    assert record.key_id == key_id_for(record.public_key)
    assert (record.person_id, record.device_label) == ("solo", "work-laptop")
    assert before <= record.enrolled_at <= after and record.enrolled_at.tzinfo is not None
    assert (record.revoked_at, record.compromised_since, record.reason) == (None, None, None)
    assert solo.store.get_key(record.key_id) == record

    again_key, again = ensure_device_key(solo)
    assert again == record and public_key_text(again_key) == record.public_key
    solo.store.close()
    reopened = open_solo(tmp_path)
    try:
        reloaded_key, reloaded = ensure_device_key(reopened)
        assert reloaded == record and public_key_text(reloaded_key) == record.public_key
        assert reopened.store.list_keys("solo") == [record]
        assert _put_key_events(reopened) == 1
        assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("device")) == [
            DEVICE_KEY_FILENAME
        ]
    finally:
        reopened.store.close()
    # The private key lives only in device.key: the database holds the id and public key.
    database = b"".join(p.read_bytes() for p in tmp_path.glob("kb.sqlite*"))
    assert key.private_bytes_raw() not in database
    assert b"PRIVATE KEY" not in database
    pem_body = b"".join(path.read_bytes().splitlines()[1:-1])
    assert pem_body not in database


def test_an_existing_device_key_without_a_record_is_enrolled_as_it_is(tmp_path: Path) -> None:
    solo = _solo(tmp_path)
    path = tmp_path / DEVICE_KEY_FILENAME
    key = generate_private_key()
    path.write_bytes(private_key_pem(key))
    path.chmod(0o600)
    try:
        loaded, record = ensure_device_key(solo)
        assert public_key_text(loaded) == public_key_text(key) == record.public_key
        assert path.read_bytes() == private_key_pem(key)
        assert solo.store.list_keys("solo") == [record]
    finally:
        solo.store.close()


def test_a_revoked_device_key_is_replaced_on_next_use(tmp_path: Path) -> None:
    solo = _solo(tmp_path)
    try:
        _, old = ensure_device_key(solo)
        old_pem = (tmp_path / DEVICE_KEY_FILENAME).read_bytes()
        solo.store.revoke_key(old.key_id, revoked_at=datetime.now(UTC), actor="solo")
        lines: list[str] = []
        key, new = ensure_device_key(solo, notify=lines.append)
        assert new.key_id != old.key_id and new.public_key == public_key_text(key)
        retired = tmp_path / f"{DEVICE_KEY_FILENAME}.revoked-{old.key_id}"
        assert retired.read_bytes() == old_pem and _mode(retired) == 0o600
        current = tmp_path / DEVICE_KEY_FILENAME
        assert _mode(current) == 0o600
        assert public_key_text(load_private_key_pem(current.read_bytes())) == new.public_key
        by_id = {k.key_id: k for k in solo.store.list_keys("solo")}
        assert set(by_id) == {old.key_id, new.key_id}
        assert by_id[old.key_id].revoked_at is not None
        assert by_id[new.key_id].revoked_at is None and by_id[new.key_id].person_id == "solo"
        assert lines == [f"enrolled a new device key {new.key_id}; {old.key_id} stays revoked"]
        # The replacement is the device's key from now on.
        assert ensure_device_key(solo, notify=lines.append)[1] == new and len(lines) == 1
    finally:
        solo.store.close()


def test_a_device_key_of_another_person_is_replaced_on_next_use(tmp_path: Path) -> None:
    solo = _solo(tmp_path)
    _, old = ensure_device_key(solo)
    solo.store.close()
    config = tmp_path / CONFIG_FILENAME
    config.write_text(config.read_text().replace('person_id = "solo"', 'person_id = "other"'))
    solo = open_solo(tmp_path)
    try:
        old_pem = (tmp_path / DEVICE_KEY_FILENAME).read_bytes()
        lines: list[str] = []
        key, new = ensure_device_key(solo, notify=lines.append)
        assert new.key_id != old.key_id and new.public_key == public_key_text(key)
        assert solo.store.get_key(new.key_id) == new and new.person_id == "other"
        retired = tmp_path / f"{DEVICE_KEY_FILENAME}.revoked-{old.key_id}"
        assert retired.read_bytes() == old_pem and _mode(retired) == 0o600
        assert _mode(tmp_path / DEVICE_KEY_FILENAME) == 0o600
        # The old record is left as it was: unrevoked and still the old person's.
        assert solo.store.get_key(old.key_id) == old
        assert old.person_id == "solo" and old.revoked_at is None
        assert solo.store.list_keys("other") == [new]
        assert lines == [f"enrolled a new device key {new.key_id}; {old.key_id} belongs to solo"]
    finally:
        solo.store.close()


def test_an_unreadable_device_key_is_a_config_error_and_stays_untouched(tmp_path: Path) -> None:
    d = str(tmp_path)
    assert runner.invoke(app, ["init", "--dir", d]).exit_code == 0
    path = tmp_path / DEVICE_KEY_FILENAME
    path.write_bytes(b"garbage")
    result = runner.invoke(app, ["add", "X.", "--dir", d])
    assert result.exit_code == 1
    assert result.stderr.splitlines() == [f"{path}: device key unreadable (ValueError)"]
    assert "Traceback" not in result.output
    assert path.read_bytes() == b"garbage"
    assert list(tmp_path.glob(f"{DEVICE_KEY_FILENAME}.revoked-*")) == []
    solo = open_solo(tmp_path)
    try:
        assert solo.store.counts_by_status() == {}
        assert not any(e.action == "put_candidate" for e in solo.store.query_audit())
    finally:
        solo.store.close()


def test_a_device_key_that_cannot_be_read_names_the_error_type(tmp_path: Path) -> None:
    solo = _solo(tmp_path)
    path = tmp_path / DEVICE_KEY_FILENAME
    path.mkdir()  # reading a directory raises an OSError
    try:
        with pytest.raises(ConfigError) as info:
            ensure_device_key(solo)
        assert str(info.value) == f"{path}: device key unreadable (IsADirectoryError)"
        assert path.is_dir() and solo.store.list_keys("solo") == []
    finally:
        solo.store.close()


# A person id of the shape kb server's sign_in mints, and another.
PERSON = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
ANOTHER_PERSON = "01BX5ZZKBKACTAV9WEVGEMMVRZ"
_TEAM_LINE = '# server_url = "https://kb.example.com"  # set to push to a team server'


def _member(directory: Path, *, server_url: str | None) -> Solo:
    """A member's install of the person PERSON, pushing to `server_url` (None: solo mode)."""
    text = default_config_toml()
    assert 'person_id = "solo"' in text and _TEAM_LINE in text
    text = text.replace('person_id = "solo"', f'person_id = "{PERSON}"')
    if server_url is not None:
        text = text.replace(_TEAM_LINE, f'server_url = "{server_url}"')
    (directory / CONFIG_FILENAME).write_text(text)
    return open_solo(directory)


def _enrolled(directory: Path, key_id: str, *, server_url: str | None) -> bool:
    solo = _member(directory, server_url=server_url)
    try:
        return is_enrolled(solo, key_id)
    finally:
        solo.store.close()


def test_record_enrolment_and_is_enrolled_bind_server_person_and_key(tmp_path: Path) -> None:
    path = tmp_path / ENROLMENT_FILE
    solo = _member(tmp_path, server_url="http://kb.test/")
    try:
        _, record = ensure_device_key(solo)
        key_id = record.key_id
        assert not is_enrolled(solo, key_id)  # no file
        record_enrolment(solo, server_url="http://kb.test//", key_id=key_id)
        assert json.loads(path.read_text()) == {
            "server_url": "http://kb.test",
            "person_id": PERSON,
            "key_id": key_id,
        }
        assert _mode(path) == 0o600
        # Each side's trailing "/" is dropped before the two are compared.
        assert is_enrolled(solo, key_id)
        assert not is_enrolled(solo, "0" * 16)  # another key, as after a rotation
    finally:
        solo.store.close()
    assert _enrolled(tmp_path, key_id, server_url="http://kb.test")
    assert not _enrolled(tmp_path, key_id, server_url=None)  # an unset server_url
    assert not _enrolled(tmp_path, key_id, server_url="http://other.test")  # another server

    recorded = path.read_text()
    malformed = [
        "{not json",
        "[]",
        json.dumps({"server_url": "http://kb.test", "person_id": PERSON}),
        json.dumps({"server_url": "http://kb.test", "person_id": PERSON, "key_id": 7}),
    ]
    for text in malformed:
        path.write_text(text)
        assert not _enrolled(tmp_path, key_id, server_url="http://kb.test"), text
    path.unlink()
    path.mkdir()  # reading a directory raises an OSError
    assert not _enrolled(tmp_path, key_id, server_url="http://kb.test")
    path.rmdir()
    path.write_text(recorded)
    assert _enrolled(tmp_path, key_id, server_url="http://kb.test")

    # Another person, once the install's identity is rewritten to them.
    rewrite_solo_identity(tmp_path, ANOTHER_PERSON, "Me")
    solo = open_solo(tmp_path)
    try:
        assert solo.person_id == ANOTHER_PERSON and not is_enrolled(solo, key_id)
    finally:
        solo.store.close()
