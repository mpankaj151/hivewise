"""The filter and chunking: what never reaches a model, and how the rest is cut for one."""

import base64

import pytest
from pydantic import ValidationError

from hivewise_core.privacy.filter import OMITTED, chunk_text, clean_text, cut_point
from hivewise_core.privacy.redact import redact_text

PEM = "\n".join(
    [
        "-----BEGIN PRIVATE KEY-----",
        *[f"FAKEsynthetic{i}" + "Qz9" * 16 for i in range(5)],
        "-----END PRIVATE KEY-----",
    ]
)
B64 = base64.b64encode(bytes(range(256)) * 3).decode()  # 1024 characters, with + and /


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


def test_fenced_block_over_4000_characters_is_omitted_whatever_its_line_count() -> None:
    inner = ["word " * 99 + "word"] * 7 + ["word " * 99 + "words"]
    assert len("\n".join(inner)) == 4000
    kept = ["```", *inner, "```"]
    assert clean_text("\n".join(kept)).split("\n") == kept
    over = ["```", *inner[:-1], inner[-1] + "s", "```"]
    assert clean_text("\n".join(["a", *over, "b"])).split("\n") == ["a", OMITTED, "b"]
    # A one-line fence round a megabyte tool result.
    assert clean_text('```json\n{"rows": [' + '{"id": 1}, ' * 100_000 + "]}\n```") == OMITTED


def test_a_line_over_4000_characters_is_omitted() -> None:
    line = "word " * 800
    assert len(line) == 4000
    assert clean_text(f"a\n{line}\nb").split("\n") == ["a", line, "b"]
    assert clean_text(f"a\n{line}x\nb").split("\n") == ["a", OMITTED, "b"]


def test_wrapped_base64_of_four_or_more_lines_is_omitted() -> None:
    wrapped = [B64[i : i + 76] for i in range(0, 760, 76)]  # 10 lines at 76 columns
    wrapped[3] += "  "  # trailing whitespace still counts
    text = "\n".join(["before", *wrapped, "after"])
    assert clean_text(text).split("\n") == ["before", OMITTED, "after"]
    three = wrapped[:3]
    assert clean_text("\n".join(["before", *three, "after"])).split("\n") == [
        "before",
        *three,
        "after",
    ]
    table = ["| name | value |", "| --- | --- |", *[f"| key{i} | {B64[:44]} |" for i in range(5)]]
    tokens = [f"tok_{i:02d}_" + "a1B2" * 4 for i in range(6)]
    assert clean_text("\n".join(table + tokens)).split("\n") == table + tokens


def test_base64url_run_on_one_line_is_omitted() -> None:
    assert clean_text("keep\nvalue: " + "Ab-_" * 50).split("\n") == ["keep", OMITTED]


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


def test_many_blocks_in_one_document_keep_every_block_whole() -> None:
    # 2000 small blocks, each with a blank line inside, in one 100 KB paragraph. Scanning
    # every block at each paragraph break and each cut made this quadratic in the block
    # count: 1 MB with 25k blocks took 38.8 s, and takes 0.05 s with blocks found by
    # position (this document: 0.144 s before, 0.007 s after).
    blocks = [
        f"-----BEGIN K{i}-----\nProc-Type: 4\n\nQUJD{i:04d}\n-----END K{i}-----"
        for i in range(2000)
    ]
    chunks = chunk_text(" ".join(blocks), max_chars=500)
    assert all(len(chunk.text) <= 500 for chunk in chunks)
    joined = "\x00".join(chunk.text for chunk in chunks)
    assert [i for i, block in enumerate(blocks) if block not in joined] == []


# Spaced numbers whose groups redaction recognises only together (ruling R21).
NUMBERS = {
    "card": "4111 1111 1111 1111",
    "iban": "GB82 WEST 1234 5698 7654 32",
    "phone": "+44 20 7946 0958",
}


def _straddling(number: str, limit: int, into: int) -> str:
    """Digit-free words, then `number` placed so index `limit` falls `into` characters in."""
    prefix = ("words " * (limit // 6 + 2))[: limit - into - 1] + " "
    return prefix + number + " and a few more words after it."


@pytest.mark.parametrize("max_chars", [500, 6000])
@pytest.mark.parametrize("label", sorted(NUMBERS))
def test_a_spaced_number_across_a_chunk_boundary_lands_whole_in_one_chunk(
    label: str, max_chars: int
) -> None:
    number = NUMBERS[label]
    for into in range(1, len(number)):  # every place inside the number the limit can fall
        chunks = chunk_text(_straddling(number, max_chars, into), max_chars=max_chars)
        assert all(len(chunk.text) <= max_chars for chunk in chunks)
        assert len([chunk for chunk in chunks if number in chunk.text]) == 1, into
        for chunk in chunks:
            redacted = redact_text(chunk.text)
            # Nothing of the number survives on either side of the boundary.
            assert not any(ch.isdigit() for ch in redacted.text), (into, redacted.text)
            assert "WEST" not in redacted.text
        assert sum(redact_text(chunk.text).counts.get(label, 0) for chunk in chunks) == 1


def test_an_oversized_paragraph_is_cut_at_a_line_break_first() -> None:
    # 43-character lines: the limit falls inside the third line, after some of its spaces.
    lines = [f"line {chr(97 + i % 26) * 3} holds a few plain words, then more" for i in range(40)]
    chunks = chunk_text("\n".join(lines), max_chars=100)
    assert all(len(chunk.text) <= 100 for chunk in chunks)
    # Every chunk is whole lines, though a space came later than each line break.
    assert all(set(chunk.text.split("\n")) <= set(lines) for chunk in chunks)
    assert "\n".join(chunk.text for chunk in chunks) == "\n".join(lines)


def test_cut_point_prefers_a_line_break_then_a_free_space_then_a_hard_cut() -> None:
    assert cut_point("alpha beta\ngamma delta", 17) == 10  # the line break, not the space
    assert cut_point("alpha beta gamma delta", 13) == 10
    card = "pay 4111 1111 1111 1111 now"
    assert cut_point(card, 12) == 3  # the spaces inside the card are not cut points
    assert cut_point(card, 23) == 23  # the space just after the card is
    assert cut_point("4111 1111 1111 1111", 10) == 10  # no free whitespace: a hard cut
    assert cut_point("x" * 50, 20) == 20
    # A line break inside a phone number is not a cut point either.
    assert cut_point("ring me at +44 20\n7946 0958 later", 20) == 10
    # The BEGIN ... END guard stays: never inside a block.
    text = "intro words\n-----BEGIN KEY-----\nQUJD\n-----END KEY-----\ntail"
    assert cut_point(text, text.index("QUJD")) == text.index("-----BEGIN")


def test_empty_text_gives_no_chunks() -> None:
    assert chunk_text("", max_chars=6000) == []
    assert chunk_text("\n \n\t\n", max_chars=6000) == []
