"""This device's signing key: `<kb dir>/device.key`, enrolled as a KeyRecord, and the local
record that a team server enrolled it for the `[solo]` person.

The private key lives only in that file (PEM PKCS8, mode 0600). It is never printed, logged
or stored in the database; only its key id and public key are. Enrolling it on a server sends
the public key only, in the link `enrolment_url` makes.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hivewise_core.errors import ConfigError
from hivewise_core.keys import (
    generate_private_key,
    key_id_for,
    load_private_key_pem,
    private_key_pem,
    public_key_text,
    sign_items,
)
from hivewise_core.records import KeyRecord
from hivewise_harvester.harvest import _write_atomically
from hivewise_harvester.solo import Solo

__all__ = [
    "DEVICE_KEY_FILENAME",
    "ENROLMENT_FILE",
    "enrolled_key_id",
    "enrolment_url",
    "ensure_device_key",
    "is_enrolled",
    "record_enrolment",
    "sign_items",
]

DEVICE_KEY_FILENAME = "device.key"
# The server, person and key a team server reported enrolled, beside kb.toml.
ENROLMENT_FILE = "enrolment.json"
_ENROLMENT_FIELDS = ("server_url", "person_id", "key_id")


def enrolment_url(server_url: str, key: Ed25519PrivateKey, *, label: str, person_id: str) -> str:
    """The server's enrol page for this key: the public key, the device label and the
    `[solo]` person it is to be enrolled for (the server refuses any other). Nothing secret
    is in it."""
    query = urlencode({"key": public_key_text(key), "label": label, "person_id": person_id})
    return f"{server_url.rstrip('/')}/enrol?{query}"


def record_enrolment(solo: Solo, *, server_url: str, key_id: str) -> None:
    """Record that `server_url` reported `key_id` enrolled for the `[solo]` person."""
    record = {"server_url": server_url.rstrip("/"), "person_id": solo.person_id, "key_id": key_id}
    _write_atomically(solo.directory / ENROLMENT_FILE, json.dumps(record, indent=2) + "\n")


def is_enrolled(solo: Solo, key_id: str) -> bool:
    """Whether the local record names `[team] server_url`, the `[solo]` person and `key_id`.

    False with no `server_url`, and for a record that is absent, unreadable or malformed, or
    names another server, another person (after the identity was rewritten) or another key
    (after a rotation).
    """
    server_url = solo.config.team.server_url
    if not server_url:
        return False
    record = _enrolment(solo)
    if record is None:
        return False
    expected = (server_url.rstrip("/"), solo.person_id, key_id)
    return tuple(record.get(field) for field in _ENROLMENT_FIELDS) == expected


def enrolled_key_id(solo: Solo) -> str | None:
    """The key id the local enrolment record names, whatever server and person it names;
    None for a record that is absent, unreadable or malformed."""
    record = _enrolment(solo)
    key_id = None if record is None else record.get("key_id")
    return key_id if isinstance(key_id, str) else None


def _enrolment(solo: Solo) -> dict[str, object] | None:
    """`enrolment.json` as a JSON object; None when it is absent, unreadable or not one."""
    try:
        record = json.loads((solo.directory / ENROLMENT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):  # JSONDecodeError and UnicodeDecodeError included
        return None
    return record if isinstance(record, dict) else None


def ensure_device_key(
    solo: Solo, *, notify: Callable[[str], None] = lambda line: None
) -> tuple[Ed25519PrivateKey, KeyRecord]:
    """This device's key and its enrolled record, creating and enrolling them as needed.

    A missing `device.key` is created and its key enrolled for the `[solo]` person; a key
    with no record is enrolled as it is. A key whose record is revoked, or belongs to a
    person other than the `[solo]` one, is set aside as `device.key.revoked-<key id>` and a
    fresh key is enrolled in its place, which `notify` reports; the old record is left as it
    is. A `device.key` that cannot be read or loaded raises ConfigError naming only the path
    and the error type, and is never replaced.
    """
    path = solo.directory / DEVICE_KEY_FILENAME
    person_id = solo.person_id
    key = _load(path)
    if key is None:
        return _enrol(solo, _create(path), person_id)
    key_id = key_id_for(public_key_text(key))
    record = solo.store.get_key(key_id)
    if record is None:
        return _enrol(solo, key, person_id)
    if record.revoked_at is not None:
        why = "stays revoked"
    elif record.person_id != person_id:
        why = f"belongs to {record.person_id}"
    else:
        return key, record
    retired = path.with_name(f"{DEVICE_KEY_FILENAME}.revoked-{key_id}")
    path.rename(retired)
    retired.chmod(0o600)
    fresh = _enrol(solo, _create(path), person_id)
    notify(f"enrolled a new device key {fresh[1].key_id}; {key_id} {why}")
    return fresh


def _load(path: Path) -> Ed25519PrivateKey | None:
    """The key in `path`, None when there is no file; ConfigError if it cannot be loaded."""
    try:
        return load_private_key_pem(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        # Name the error type only: the file's contents are a private key.
        raise ConfigError(f"{path}: device key unreadable ({type(exc).__name__})") from None


def _create(path: Path) -> Ed25519PrivateKey:
    """A fresh key written to `path`, which must not exist, readable by its owner only."""
    key = generate_private_key()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(private_key_pem(key))
    return key


def _enrol(
    solo: Solo, key: Ed25519PrivateKey, person_id: str
) -> tuple[Ed25519PrivateKey, KeyRecord]:
    public = public_key_text(key)
    record = KeyRecord(
        key_id=key_id_for(public),
        person_id=person_id,
        device_label=solo.config.solo.device_label,
        public_key=public,
        enrolled_at=datetime.now(UTC),  # Solo carries no clock
    )
    solo.store.put_key(record, actor=person_id)
    return key, record
