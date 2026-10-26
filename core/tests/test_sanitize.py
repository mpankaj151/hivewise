from hivewise_core.sanitize import one_line_safe


def test_one_line_safe_replaces_control_and_whitespace_with_spaces() -> None:
    assert one_line_safe("a\nb\tc\x07d  e") == "a b c d e"
    assert one_line_safe("x" * 50, limit=10) == "x" * 10


def test_one_line_safe_drops_format_characters() -> None:
    # A bidi override could visually reorder the line; format characters go, not become spaces.
    assert one_line_safe("a‮b​c") == "abc"
    assert one_line_safe("﻿soft­hy‍phen‌") == "softhyphen"
    assert one_line_safe("a\nb\tc\x07d  e") == "a b c d e"
