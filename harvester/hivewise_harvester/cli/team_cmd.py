"""The kb team commands: key list."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import typer

from hivewise_core.records import KeyRecord
from hivewise_core.sanitize import one_line_safe
from hivewise_harvester import team
from hivewise_harvester.cli._common import DirOption, JsonOption, _with_solo
from hivewise_harvester.keys import ensure_device_key
from hivewise_harvester.solo import Solo

key_app = typer.Typer(help="Your device signing keys.", no_args_is_help=True)


def _when(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _key_dict(key: KeyRecord) -> dict[str, str | None]:
    # Never the public key or the device.key file: the id names the key.
    return {
        "key_id": key.key_id,
        "device_label": key.device_label,
        "enrolled_at": key.enrolled_at.isoformat(),
        "revoked_at": _when(key.revoked_at),
        "compromised_since": _when(key.compromised_since),
    }


@key_app.command(name="list")
def key_list(as_json: JsonOption = False, directory: DirOption = Path(".")) -> None:
    """List your keys: id, device label, enrolled, revoked and compromised-since. This
    device's key is created and enrolled first when it needs one."""

    def body(solo: Solo) -> int:
        ensure_device_key(solo, notify=lambda line: typer.echo(line, err=True))
        person = team.ensure_person(solo)
        keys = solo.store.list_keys(person.person_id)
        if as_json:
            typer.echo(json.dumps([_key_dict(key) for key in keys], indent=2))
            return 0
        for key in keys:
            typer.echo(
                f"{key.key_id}  {one_line_safe(key.device_label)}  "
                f"enrolled {key.enrolled_at.isoformat()}  "
                f"revoked {_when(key.revoked_at) or '-'}  "
                f"compromised-since {_when(key.compromised_since) or '-'}"
            )
        return 0

    _with_solo(directory, body)
