import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hivewise_connectors.sessions.facets import (
    Facet,
    latest_facet_model,
    load_facet,
    render_facet,
    session_browser_present,
)

SESSION = "5f0c1a2e-7b3d-4e8f-9a10-2b3c4d5e6f70"
# The facet file's mtime: it dates a facet whose _meta gives no usable enrichment time.
FILE_MTIME = datetime(2026, 10, 2, 8, 30, tzinfo=UTC)


def write_facet(directory: Path, session_id: str, content: str | bytes) -> Path:
    path = directory / "facets" / f"{session_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)
    return path


def test_load_facet_reads_meta_and_ignores_unknown_keys(fixtures: Path) -> None:
    raw = json.loads((fixtures / "facets" / f"{SESSION}.json").read_text())
    assert {"reusability", "outcome", "files_touched"} <= raw.keys()  # unknown to Facet

    facet = load_facet(fixtures, SESSION)

    assert facet == Facet(
        session_id=SESSION,  # the file carries none: it comes from the argument
        brief_summary="Added a CSV export with a header row to the monthly ledger report.",
        goal="Export the monthly ledger report as CSV.",
        accomplishments=[
            "Added a CSV export to the monthly ledger report.",
            "Wrote a header row before the data rows.",
        ],
        key_decisions=["The header row is written before any data row."],
        explorations=[],
        open_threads=["ledger.csv now holds every account's full history and has grown large."],
        provider="claude-headless",
        model="claude-haiku-4-5",
        enriched_at=datetime(2026, 10, 1, 11, 20, 0, 150897, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    ("meta", "provider", "model", "enriched_at"),
    [
        (
            {"enriched_at": "2026-10-01T11:20:00Z"},
            None,
            None,
            datetime(2026, 10, 1, 11, 20, tzinfo=UTC),
        ),
        (
            {"enriched_at": "2026-10-01T11:20:00"},
            None,
            None,
            datetime(2026, 10, 1, 11, 20, tzinfo=UTC),
        ),
        ({"enriched_at": "yesterday", "provider": "codex"}, "codex", None, FILE_MTIME),
        ({"enriched_at": 1759317600, "model": "gpt-5"}, None, "gpt-5", FILE_MTIME),
        ({"provider": 7, "model": None}, None, None, FILE_MTIME),
        ("not a dict", None, None, FILE_MTIME),
    ],
)
def test_load_facet_reads_meta_leniently(
    tmp_path: Path,
    meta: object,
    provider: str | None,
    model: str | None,
    enriched_at: datetime,
) -> None:
    """A missing or odd ``_meta`` value is unknown, never a reason to drop the summary.

    Without a usable ``_meta.enriched_at``, the file's mtime dates the facet (ruling R31).
    """
    path = write_facet(tmp_path, SESSION, json.dumps({"brief_summary": "Kept.", "_meta": meta}))
    ns = int(FILE_MTIME.timestamp()) * 10**9
    os.utime(path, ns=(ns, ns))

    facet = load_facet(tmp_path, SESSION)

    assert facet is not None and facet.brief_summary == "Kept."
    assert (facet.provider, facet.model, facet.enriched_at) == (provider, model, enriched_at)


def test_load_facet_missing_or_malformed_is_none(tmp_path: Path) -> None:
    assert load_facet(tmp_path / "absent", SESSION) is None  # no session-browser directory
    assert load_facet(tmp_path, SESSION) is None  # no facet for the session

    write_facet(tmp_path, SESSION, '{"brief_summary": "truncated')
    assert load_facet(tmp_path, SESSION) is None  # not JSON
    write_facet(tmp_path, SESSION, b'{"brief_summary": "\xff\xfe"}')
    assert load_facet(tmp_path, SESSION) is None  # not UTF-8
    write_facet(tmp_path, SESSION, '["Summary"]')
    assert load_facet(tmp_path, SESSION) is None  # not an object
    write_facet(tmp_path, SESSION, '{"accomplishments": "one string, not a list"}')
    assert load_facet(tmp_path, SESSION) is None  # fails validation
    write_facet(tmp_path, SESSION, '{"brief_summary": 5}')
    assert load_facet(tmp_path, SESSION) is None  # fails validation

    (tmp_path / "facets" / "other.json").mkdir()
    assert load_facet(tmp_path, "other") is None  # a directory where the file should be

    write_facet(tmp_path / "elsewhere", "planted", '{"brief_summary": "Not a facet."}')
    assert load_facet(tmp_path, "../elsewhere/facets/planted") is None  # no path traversal


def test_session_browser_present_means_its_registry_exists(tmp_path: Path) -> None:
    assert not session_browser_present(tmp_path / "absent")
    write_facet(tmp_path, SESSION, "{}")
    assert not session_browser_present(tmp_path)  # facets alone are not an installation
    (tmp_path / "registry.db").write_bytes(b"")
    assert session_browser_present(tmp_path)


def test_render_facet_omits_empty_sections() -> None:
    full = Facet(
        session_id=SESSION,
        brief_summary="Added a CSV export.",
        goal="Export the ledger.",
        accomplishments=["Wrote the exporter.", "Added a header row."],
        key_decisions=["Header first."],
        explorations=["Tried streaming rows."],
        open_threads=["The file is large."],
    )
    assert render_facet(full) == (
        "Summary: Added a CSV export.\n"
        "Goal: Export the ledger.\n"
        "Accomplishments:\n"
        "- Wrote the exporter.\n"
        "- Added a header row.\n"
        "Key decisions:\n"
        "- Header first.\n"
        "Explorations:\n"
        "- Tried streaming rows.\n"
        "Open threads:\n"
        "- The file is large."
    )

    sparse = Facet(
        session_id=SESSION,
        brief_summary="",
        goal="  Export the ledger.  ",
        accomplishments=[],
        key_decisions=["", "  "],
        explorations=["Tried streaming rows.", " "],
    )
    assert render_facet(sparse) == (
        "Goal: Export the ledger.\nExplorations:\n- Tried streaming rows."
    )
    assert render_facet(Facet(session_id=SESSION)) == ""


def _facet_meta(directory: Path, session_id: str, meta: dict[str, object], *, at: int) -> None:
    path = write_facet(directory, session_id, json.dumps({"_meta": meta}))
    os.utime(path, (at, at))


def test_latest_facet_model_names_the_newest_facets_summariser(tmp_path: Path) -> None:
    assert latest_facet_model(tmp_path) is None  # no facets directory
    _facet_meta(tmp_path, "old", {"provider": "openai-api", "model": "gpt-old"}, at=1_700_000_000)
    _facet_meta(tmp_path, "new", {"model": "claude-haiku-4-5"}, at=1_800_000_000)
    assert latest_facet_model(tmp_path) == "claude-haiku-4-5"
    _facet_meta(tmp_path, "newest", {}, at=1_900_000_000)
    assert latest_facet_model(tmp_path) is None  # the newest names no model


def test_latest_facet_model_prints_one_safe_line(tmp_path: Path) -> None:
    # kb status prints this (298): a crafted _meta must not add lines, escape codes or a
    # credential to the terminal.
    meta = {
        "provider": "openai\nINJECTED: text leaves this machine: no\x1b[2J",
        "model": "https://ops-user:hunter2@proxy.example.com/v1/" + "m" * 100,
    }
    _facet_meta(tmp_path, "crafted", meta, at=1_800_000_000)
    shown = latest_facet_model(tmp_path)
    assert shown is not None
    assert shown.isprintable() and len(shown) == 80
    assert "\n" not in shown and "\x1b" not in shown
    assert "ops-user" not in shown and "hunter2" not in shown
    assert shown.startswith("openaiINJECTED: text leaves this machine: no[2J/https://proxy.")
