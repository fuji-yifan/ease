from __future__ import annotations

import codecs
import difflib
import re

BLOCK_BEGIN = "<!-- ease:begin -->"
BLOCK_END = "<!-- ease:end -->"
LEGACY_BLOCK_BEGIN = "<!-- agentclinic:begin -->"
LEGACY_BLOCK_END = "<!-- agentclinic:end -->"


def unified_diff(rel_path: str, old: str, new: str, *, context: int = 3) -> str:
    """Return a unified diff between two versions of a project file."""
    if old == new:
        return ""
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            n=context,
        )
    )


def upsert_guidance_block(text: str, lines: list[str]) -> str:
    """Insert or replace the EASE guidance block at the end of ``text``.

    The block is delimited by HTML comments so it is idempotent: re-running the
    advisor replaces the previous block instead of appending duplicates. Files
    that still carry the legacy agentclinic markers are updated in place.
    """
    if LEGACY_BLOCK_BEGIN in text:
        begin, end_marker = LEGACY_BLOCK_BEGIN, LEGACY_BLOCK_END
    else:
        begin, end_marker = BLOCK_BEGIN, BLOCK_END
    block = "\n".join([begin, *lines, end_marker])
    start = text.find(begin)
    if start != -1:
        end = text.find(end_marker, start)
        if end != -1:
            end += len(end_marker)
            tail = text[end:].lstrip("\n")
            body = text[:start].rstrip("\n")
            new = f"{body}\n\n{block}" if body else block
            if tail:
                new = f"{new}\n\n{tail}"
            return new if new.endswith("\n") else new + "\n"
    body = text.rstrip("\n")
    new = f"{body}\n\n{block}" if body else block
    return new + "\n"


def render_diff(files: list[dict[str, str]]) -> str:
    """Concatenate file diffs into one reviewable patch."""
    chunks = [item["diff"] for item in files if item.get("diff")]
    return "\n".join(chunk if chunk.endswith("\n") else chunk + "\n" for chunk in chunks)


def normalize_newlines(text: str) -> str:
    """Normalize CRLF/CR line endings to LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def detect_newline(text: str) -> str:
    """Return the dominant newline style: ``\\n``, ``\\r\\n``, ``\\r`` or ``mixed``."""
    crlf = text.count("\r\n")
    without_crlf = text.replace("\r\n", "")
    lf = without_crlf.count("\n")
    cr = without_crlf.count("\r")
    if crlf and (lf or cr):
        return "mixed"
    if cr and lf:
        return "mixed"
    if crlf:
        return "\r\n"
    if cr:
        return "\r"
    return "\n"


_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def diff_hunks(diff: str) -> list[dict[str, int]]:
    """Parse unified-diff hunk headers into structured line-range records."""
    hunks: list[dict[str, int]] = []
    current: dict[str, int] | None = None
    for raw in diff.splitlines():
        match = _HUNK_RE.match(raw)
        if match:
            current = {
                "old_start": int(match.group(1)),
                "old_count": int(match.group(2) or 1),
                "new_start": int(match.group(3)),
                "new_count": int(match.group(4) or 1),
                "added": 0,
                "removed": 0,
            }
            hunks.append(current)
            continue
        if current is None:
            continue
        if raw.startswith("+++") or raw.startswith("---"):
            continue
        if raw.startswith("+"):
            current["added"] += 1
        elif raw.startswith("-"):
            current["removed"] += 1
    return hunks


def diff_stats(diff: str) -> dict[str, object]:
    """Return hunks plus total added/removed line counts for a unified diff."""
    hunks = diff_hunks(diff)
    return {
        "hunks": hunks,
        "added_lines": sum(item["added"] for item in hunks),
        "removed_lines": sum(item["removed"] for item in hunks),
    }


def encode_guidance_text(
    text: str,
    lines: list[str],
    *,
    newline: str = "\n",
    bom: bool = False,
) -> bytes:
    """Apply the EASE guidance block and encode with the original newline style.

    Generation and write-back both call this helper so ``after_sha256`` always
    matches the bytes the writer produces.
    """
    if newline not in ("\n", "\r\n"):
        raise ValueError(f"unsupported newline style: {newline!r}")
    normalized = normalize_newlines(text)
    rendered = upsert_guidance_block(normalized, lines)
    if newline == "\r\n":
        rendered = rendered.replace("\n", "\r\n")
    data = rendered.encode("utf-8")
    return (codecs.BOM_UTF8 + data) if bom else data
