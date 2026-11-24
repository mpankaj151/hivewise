import unicodedata
from pathlib import Path

from hivewise_core.sanitize import holds_unstorable, one_line_safe, storable

REPO = Path(__file__).resolve().parents[2]
PACKAGES = ("core", "adapters", "connectors", "harvester", "evals")


def _invisible(c: str) -> bool:
    """A format character (bidi overrides, zero-width ones, the BOM), a line or paragraph
    separator, or a space character other than the plain space."""
    category = unicodedata.category(c)
    return category in ("Cf", "Zl", "Zp") or (category == "Zs" and c != " ")


def test_no_python_source_holds_a_raw_invisible_character() -> None:
    # One in a literal cannot be seen in review or a diff: a test writes it as an escape.
    found = [
        f"{path.relative_to(REPO)}:{number}"
        for package in PACKAGES
        for path in sorted((REPO / package).rglob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1)
        if any(map(_invisible, line))
    ]
    assert found == []


def test_one_line_safe_replaces_control_and_whitespace_with_spaces() -> None:
    assert one_line_safe("a\nb\tc\x07d  e") == "a b c d e"
    assert one_line_safe("x" * 50, limit=10) == "x" * 10


def test_one_line_safe_drops_format_characters() -> None:
    # A bidi override could visually reorder the line; format characters go, not become spaces.
    assert one_line_safe("a\u202eb\u200bc") == "abc"
    assert one_line_safe("\ufeffsoft\u00adhy\u200dphen\u200c") == "softhyphen"
    assert one_line_safe("a\nb\tc\x07d  e") == "a b c d e"


def test_storable_drops_nul_and_replaces_lone_surrogates() -> None:
    assert storable("a\x00b\ud83dc") == "ab\ufffdc"
    assert holds_unstorable({"k\x00": ["fine"]}) and holds_unstorable(["a", {"b": "\udc00"}])
    assert not holds_unstorable({"a": ["b", 1, None, {"c": "\u00e9"}]})
