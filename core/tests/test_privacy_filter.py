"""The filter and chunking: what never reaches a model, and how the rest is cut for one."""

import pytest
from pydantic import ValidationError

from hivewise_core.privacy.filter import OMITTED, chunk_text, clean_text

PEM = "\n".join(
    [
        "-----BEGIN PRIVATE KEY-----",
        *[f"FAKEsynthetic{i}" + "Qz9" * 16 for i in range(5)],
        "-----END PRIVATE KEY-----",
    ]
)


def test_long_fenced_block_is_omitted_and_short_one_kept() -> None:
    long_block = ["```python", *[f"line {i}" for i in range(31)], "```"]
    short_block = ["~~~", *[f"keep {i}" for i in range(30)], "~~~"]
    text = "\n".join(["before", *long_block, "between", *short_block, "after"])
    assert clean_text(text).split("\n") == ["before", OMITTED, "between", *short_block, "after"]


def test_fences_close_only_on_a_matching_fence_and_an_open_one_runs_to_the_end() -> None:
    # A ~~~ line inside a ``` block is content, and a block that never closes is still one.
    inner = ["~~~", *[f"line {i}" for i in range(29)], "~~~"]
    assert clean_text("\n".join(["intro", "```", *inner])).split("\n") == ["intro", OMITTED]
    short_open = ["```sh", *[f"line {i}" for i in range(30)]]
    assert clean_text("\n".join(short_open)).split("\n") == short_open


def test_base64_run_and_binary_lines_are_removed() -> None:
    blob = "QUJD" * 50  # a run of exactly 200 base64 characters
    lines = [
        "keep me",
        f'"image": "{blob}"',
        "a run one short stays " + blob[:199],
        "x" * 97 + "\x00\x01\x02",  # 3% non-printable: dropped
        "y" * 98 + "\x00\x01",  # exactly 2%: kept
        "tabs\tand\tspaces are whitespace, not binary",
        "after",
    ]
    assert clean_text("\n".join(lines)).split("\n") == [
        "keep me",
        OMITTED,
        lines[2],
        lines[4],
        lines[5],
        "after",
    ]


def test_blank_line_runs_collapse_to_two() -> None:
    assert clean_text("one\n\n\n\n\ntwo\n \n\t\n\nthree\n\nfour") == (
        "one\n\n\ntwo\n \n\t\nthree\n\nfour"
    )
    assert clean_text("") == ""


def test_chunks_never_exceed_max_chars_and_keep_order() -> None:
    paragraphs = [f"{i:02d} " + chr(ord("a") + i) * 697 for i in range(20)]  # 700 chars each
    text = "\n\n".join(paragraphs)
    chunks = chunk_text(text, max_chars=6000)
    assert all(len(chunk.text) <= 6000 for chunk in chunks)
    assert [chunk.index for chunk in chunks] == list(range(len(chunks)))
    assert "\n\n".join(chunk.text for chunk in chunks) == text
    assert len(chunks) == 3  # 8 + 8 + 4: a ninth paragraph would make 6316 characters
    with pytest.raises(ValidationError):
        chunks[0].text = "changed"  # type: ignore[misc]


def test_oversized_paragraph_splits_at_whitespace() -> None:
    words = " ".join(f"word{i:03d}" for i in range(300))
    chunks = chunk_text(words, max_chars=100)
    assert all(len(chunk.text) <= 100 for chunk in chunks)
    assert " ".join(chunk.text for chunk in chunks) == words  # every cut fell on a space
    # A paragraph after the oversized one packs onto its last piece.
    tail = chunk_text(words[:150] + "\n\nnext", max_chars=100)
    assert [chunk.text for chunk in tail] == [words[:95], words[96:150] + "\n\nnext"]
    # Over the limit only by its indentation: the indent goes, not the limit.
    assert [chunk.text for chunk in chunk_text("   " + "x" * 99, max_chars=100)] == ["x" * 99]


def test_whitespace_free_token_is_hard_split_at_the_limit() -> None:
    chunks = chunk_text("x" * 250, max_chars=100)
    assert [chunk.text for chunk in chunks] == ["x" * 100, "x" * 100, "x" * 50]
    with pytest.raises(ValueError, match="max_chars"):
        chunk_text("text", max_chars=0)


def test_oversized_paragraph_never_splits_inside_a_pem_block() -> None:
    text = "alpha " * 20 + "\n" + PEM + "\n" + "omega " * 20
    chunks = chunk_text(text, max_chars=450)
    assert all(len(chunk.text) <= 450 for chunk in chunks)
    assert [chunk.text for chunk in chunks if PEM in chunk.text] != []
    assert chunks[0].text == ("alpha " * 20).strip()  # cut before the BEGIN line


def test_blank_line_inside_a_pem_block_is_not_a_paragraph_break() -> None:
    # An encrypted PEM key has a blank line after its headers.
    header = "-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,00FF"
    body = PEM.split("\n", 1)[1].replace("PRIVATE KEY", "RSA PRIVATE KEY")
    block = header + "\n\n" + body
    chunks = chunk_text("a" * 200 + "\n\n" + block + "\n\nlast words", max_chars=450)
    assert [chunk.text for chunk in chunks] == ["a" * 200, block + "\n\nlast words"]


def test_a_block_runs_from_its_begin_marker_to_the_nearest_end() -> None:
    # Text before BEGIN on its line, and an earlier BEGIN that never ends, stay outside it.
    text = "-----BEGIN NOTE----- never ended " + "x" * 300 + PEM + " tail"
    chunks = chunk_text(text, max_chars=400)
    assert [chunk.text for chunk in chunks] == [text[:333], PEM + " tail"]


def test_pem_block_longer_than_max_chars_is_hard_split() -> None:
    chunks = chunk_text(PEM, max_chars=100)
    assert all(len(chunk.text) <= 100 for chunk in chunks)
    assert "".join(chunk.text for chunk in chunks).replace("\n", "") == PEM.replace("\n", "")


def test_empty_text_gives_no_chunks() -> None:
    assert chunk_text("", max_chars=6000) == []
    assert chunk_text("\n \n\t\n", max_chars=6000) == []
