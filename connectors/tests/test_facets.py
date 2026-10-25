import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hivewise_connectors.sessions.facets import (
    Facet,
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
