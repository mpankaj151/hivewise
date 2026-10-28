"""The kb team commands: key list and disputes."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import typer

from hivewise_core import serving
from hivewise_core.config import build_classifier
from hivewise_core.disputes import reroute_open_disputes
from hivewise_core.records import Dispute, KeyRecord
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Item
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


def _member_line(member: Item) -> str:
    """One dispute member: id, status, valid_from date (` explicit` when stated), and its
    first source's type and link, then its claim, each text field one safe line."""
    core = member.core
    source = core.sources[0]
    explicit = " explicit" if core.valid_from_explicit else ""
    return (
        f"  {core.id}  {member.status.value}  {core.valid_from.date().isoformat()}{explicit}  "
        f"{one_line_safe(source.type)}  {one_line_safe(source.link)}  {one_line_safe(core.claim)}"
    )


def _dispute_dict(solo: Solo, dispute: Dispute) -> dict[str, Any]:
    members: list[dict[str, Any]] = []
    for member_id in dispute.item_ids:
        member = solo.store.get(member_id, solo.reader)
        if member is None:
            members.append({"id": member_id, "missing": True})
        else:  # every source, with its captured_at
            members.append(serving._citation(member).model_dump(mode="json"))
    return {"id": dispute.id, "scope": dispute.scope, "owner": dispute.owner, "members": members}


def disputes(as_json: JsonOption = False, directory: DirOption = Path(".")) -> None:
    """List the open disputes you can read: each one's scope and owner, then each member's
    status, valid-from date, source and claim; a member no longer stored shows as missing.
    Routing runs again first for a dispute whose owner is no longer eligible."""

    def body(solo: Solo) -> int:
        # The context classifies nothing, so it has no spend to keep.
        context = team.ingest_context(solo, build_classifier(solo.config))
        reroute_open_disputes(solo.store, context=context, actor=solo.person_id)
        found = team.readable_disputes(solo)
        if as_json:
            typer.echo(json.dumps([_dispute_dict(solo, dispute) for dispute in found], indent=2))
            return 0
        for dispute in found:
            owner = "(none eligible)" if dispute.owner is None else one_line_safe(dispute.owner)
            typer.echo(f"dispute {dispute.id}  scope {one_line_safe(dispute.scope)}  owner {owner}")
            for member_id in dispute.item_ids:
                member = solo.store.get(member_id, solo.reader)
                typer.echo(f"  {member_id}  (missing)" if member is None else _member_line(member))
        return 0

    _with_solo(directory, body)
