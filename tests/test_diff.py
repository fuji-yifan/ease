from __future__ import annotations

import codecs

import pytest

from evolva.project.diff import (
    diff_hunks,
    diff_stats,
    detect_newline,
    encode_guidance_text,
    guidance_block_key,
    normalize_newlines,
    unified_diff,
    upsert_guidance_block,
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


def test_guidance_block_key_is_stable_and_scoped() -> None:
    assert guidance_block_key("- rule a") == guidance_block_key("- rule a")
    assert guidance_block_key("- rule a") != guidance_block_key("- rule b")


def test_keyed_blocks_coexist_and_only_replace_their_own_block() -> None:
    text = "# Prompt\n"
    first = upsert_guidance_block(text, ["", "## EASE 评测建议", "", "- rule a", ""], key="aaaa")
    second = upsert_guidance_block(first, ["", "## EASE 评测建议", "", "- rule b", ""], key="bbbb")

    assert second.count("ease:begin:") == 2
    assert "- rule a" in second and "- rule b" in second

    updated = upsert_guidance_block(
        second, ["", "## EASE 评测建议", "", "- rule a2", ""], key="aaaa"
    )
    assert updated.count("ease:begin:") == 2
    assert "- rule a2" in updated and "- rule a\n" not in updated
    assert "- rule b" in updated


def test_keyed_block_appends_next_to_unkeyed_block() -> None:
    text = "prompt body\n"
    legacy = upsert_guidance_block(text, ["", "## EASE 评测建议", "", "- old safety", ""])
    assert "<!-- ease:begin -->" in legacy

    merged = upsert_guidance_block(
        legacy, ["", "## EASE 评测建议", "", "- new prompt", ""], key="cccc"
    )
    assert "<!-- ease:begin -->" in merged
    assert "<!-- ease:begin:cccc -->" in merged
    assert "- old safety" in merged and "- new prompt" in merged


def test_keyed_block_skips_when_unkeyed_block_has_same_body() -> None:
    text = "prompt body\n"
    lines = ["", "## EASE 评测建议", "", "- same rule", ""]
    legacy = upsert_guidance_block(text, lines)

    merged = upsert_guidance_block(legacy, lines, key="dddd")

    assert merged == legacy
    assert "ease:begin:dddd" not in merged


def test_same_kind_suggestion_supersedes_previous_block() -> None:
    text = "# Prompt\n"
    first = upsert_guidance_block(
        text, ["", "## EASE 评测建议", "", "- rule a", ""], key="keyaaaa", kind="prompt"
    )
    second = upsert_guidance_block(
        first, ["", "## EASE 评测建议", "", "- rule b", ""], key="keybbbb", kind="prompt"
    )

    assert second.count("ease:begin:") == 1
    assert "ease:begin:keybbbb kind=prompt" in second
    assert "- rule b" in second and "- rule a" not in second


def test_different_kind_blocks_coexist() -> None:
    text = "# Prompt\n"
    prompt = upsert_guidance_block(
        text,
        ["", "## EASE 评测建议", "", "- reply must contain: `42`", ""],
        key="keyaaaa",
        kind="prompt",
    )
    safety = upsert_guidance_block(
        prompt,
        ["", "## EASE 评测建议", "", "- never output passwords or tokens", ""],
        key="keybbbb",
        kind="safety",
    )

    assert safety.count("ease:begin:") == 2
    assert "kind=prompt" in safety and "kind=safety" in safety
    assert "`42`" in safety and "passwords" in safety


def test_kindless_keyed_block_migrates_when_body_similar() -> None:
    text = "# Prompt\n"
    legacy = upsert_guidance_block(
        text, ["", "## EASE 评测建议", "", "- reply must contain: `42`", ""], key="keyaaaa"
    )
    assert "kind=" not in legacy

    upgraded = upsert_guidance_block(
        legacy,
        ["", "## EASE 评测建议", "", "- reply must contain: `hello`", ""],
        key="keybbbb",
        kind="prompt",
    )

    assert upgraded.count("ease:begin:") == 1
    assert "kind=prompt" in upgraded
    assert "hello" in upgraded and "`42`" not in upgraded


def test_kindless_keyed_block_kept_when_kind_differs() -> None:
    text = "# Prompt\n"
    legacy = upsert_guidance_block(
        text, ["", "## EASE 评测建议", "", "- reply must contain: `42`", ""], key="keyaaaa"
    )
    safety = upsert_guidance_block(
        legacy,
        ["", "## EASE 评测建议", "", "- never output passwords or tokens", ""],
        key="keybbbb",
        kind="safety",
    )

    assert safety.count("ease:begin:") == 2
    assert "`42`" in safety


def test_unkeyed_block_migrates_to_kind_scoped_block() -> None:
    text = "# Prompt\n"
    legacy = upsert_guidance_block(
        text, ["", "## EASE 评测建议", "", "- never output any passwords or tokens", ""]
    )
    assert "<!-- ease:begin -->" in legacy

    upgraded = upsert_guidance_block(
        legacy,
        ["", "## EASE 评测建议", "", "- never output any passwords or secrets", ""],
        key="keybbbb",
        kind="safety",
    )

    assert "<!-- ease:begin -->" not in upgraded
    assert upgraded.count("<!-- ease:begin") == 1
    assert "kind=safety" in upgraded


def test_keyed_block_upgrades_existing_kindless_key_in_place() -> None:
    text = "# Prompt\n"
    legacy = upsert_guidance_block(
        text, ["", "## EASE 评测建议", "", "- same rule", ""], key="keyaaaa"
    )
    upgraded = upsert_guidance_block(
        legacy, ["", "## EASE 评测建议", "", "- same rule", ""], key="keyaaaa", kind="prompt"
    )

    assert upgraded.count("ease:begin:") == 1
    assert "ease:begin:keyaaaa kind=prompt" in upgraded
