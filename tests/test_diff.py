from __future__ import annotations

import codecs

import pytest

from evolva.project.diff import (
    diff_hunks,
    diff_stats,
    detect_newline,
    encode_guidance_text,
    normalize_newlines,
    unified_diff,
)


def test_detect_newline_styles() -> None:
    assert detect_newline("a\nb\n") == "\n"
    assert detect_newline("a\r\nb\r\n") == "\r\n"
    assert detect_newline("a\rb\r") == "\r"
    assert detect_newline("a\r\nb\nc") == "mixed"
    assert detect_newline("a\rb\nc") == "mixed"


def test_normalize_newlines() -> None:
    assert normalize_newlines("a\r\nb\rc\n") == "a\nb\nc\n"


def test_diff_hunks_single_and_multiple() -> None:
    old = "a\nb\nc\n"
    new = "a\nB\nc\n"
    diff = unified_diff("x.md", old, new)
    hunks = diff_hunks(diff)
    assert hunks == [
        {
            "old_start": 1,
            "old_count": 3,
            "new_start": 1,
            "new_count": 3,
            "added": 1,
            "removed": 1,
        }
    ]


def test_diff_hunks_counts_totals() -> None:
    old = "\n".join(f"line {i}" for i in range(20)) + "\n"
    new = old + "\n## EASE 评测建议\n\n- do better\n"
    stats = diff_stats(unified_diff("x.md", old, new))
    assert stats["added_lines"] == 4
    assert stats["removed_lines"] == 0
    assert len(stats["hunks"]) == 1
    hunk = stats["hunks"][0]
    assert hunk["new_start"] - hunk["old_start"] == 0
    assert hunk["new_count"] - hunk["old_count"] == 4


def test_diff_hunks_empty_diff() -> None:
    assert diff_hunks("") == []
    assert diff_stats("") == {"hunks": [], "added_lines": 0, "removed_lines": 0}


def test_encode_guidance_text_preserves_lf() -> None:
    text = "hello\nworld\n"
    data = encode_guidance_text(text, ["", "hint", ""])
    assert data.decode("utf-8").endswith("<!-- ease:end -->\n")
    assert b"\r\n" not in data


def test_encode_guidance_text_preserves_crlf() -> None:
    text = "hello\r\nworld\r\n"
    data = encode_guidance_text(text, ["", "hint", ""], newline="\r\n")
    decoded = data.decode("utf-8")
    assert "<!-- ease:begin -->" in decoded
    assert "\r\n" in decoded
    assert "\n" not in decoded.replace("\r\n", "")


def test_encode_guidance_text_preserves_bom() -> None:
    text = "hello\n"
    data = encode_guidance_text(text, ["", "hint", ""], bom=True)
    assert data.startswith(codecs.BOM_UTF8)
    assert b"<!-- ease:begin -->" in data


def test_encode_guidance_text_idempotent_block() -> None:
    text = "hello\n"
    first = encode_guidance_text(text, ["", "hint", ""])
    second = encode_guidance_text(first.decode("utf-8"), ["", "hint", ""])
    assert first == second


def test_encode_guidance_text_rejects_unusual_newline() -> None:
    with pytest.raises(ValueError):
        encode_guidance_text("a\r\nb\n", ["", "hint", ""], newline="mixed")
