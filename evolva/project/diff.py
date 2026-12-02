from __future__ import annotations

import codecs
import difflib
import hashlib
import re

BLOCK_BEGIN = "<!-- ease:begin -->"
BLOCK_END = "<!-- ease:end -->"
LEGACY_BLOCK_BEGIN = "<!-- agentclinic:begin -->"
LEGACY_BLOCK_END = "<!-- agentclinic:end -->"


_MIGRATION_SIMILARITY = 0.6
_KEYED_BLOCK_RE = re.compile(r"<!-- ease:begin(?::(?P<key>[\w-]+))?(?: kind=(?P<kind>[a-z_]+))? -->")


def guidance_block_key(guidance: str) -> str:
    """Stable block identifier for one suggestion: the guidance text hash."""
    return hashlib.sha256(guidance.encode("utf-8")).hexdigest()[:8]


def block_markers(key: str | None, kind: str | None = None) -> tuple[str, str]:
    if key:
        begin = f"<!-- ease:begin:{key} -->"
        if kind:
            begin = f"<!-- ease:begin:{key} kind={kind} -->"
        return begin, f"<!-- ease:end:{key} -->"
    return BLOCK_BEGIN, BLOCK_END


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


def _find_block(text: str, begin: str, end: str) -> tuple[int, int] | None:
    start = text.find(begin)
    if start == -1:
        return None
    stop = text.find(end, start)
    if stop == -1:
        return None
    return start, stop + len(end)


def _normalized_body(inner: str) -> str:
    return "\n".join(line.strip() for line in inner.strip().splitlines() if line.strip())


def _iter_keyed_blocks(text: str):
    """Yield ``(match, bounds)`` for every per-suggestion (keyed) ease block."""
    for match in _KEYED_BLOCK_RE.finditer(text):
        key = match.group("key")
        if not key:
            continue
        end_marker = f"<!-- ease:end:{key} -->"
        stop = text.find(end_marker, match.end())
        if stop == -1:
            continue
        yield match, (match.start(), stop + len(end_marker))


def _similarity_body(text: str) -> str:
    """Body lines without Markdown headings, used to match block generations."""
    lines = [line.strip() for line in text.strip().splitlines()]
    return "\n".join(line for line in lines if line and not line.startswith("#"))


def _bodies_similar(old_inner: str, new_inner: str) -> bool:
    """Best line-level match: suggestion templates stay stable across runs, so
    a single strongly matching guidance line identifies the same suggestion."""
    old_lines = _similarity_body(old_inner).splitlines()
    new_lines = _similarity_body(new_inner).splitlines()
    if not old_lines or not new_lines:
        return False
    best = max(
        difflib.SequenceMatcher(None, old, new).ratio()
        for old in old_lines
        for new in new_lines
    )
    return best >= _MIGRATION_SIMILARITY


def _superseded_bounds(
    text: str, *, key: str, kind: str, new_inner: str
) -> list[tuple[int, int]]:
    """Blocks a new kind-scoped suggestion replaces.

    Same-kind suggestions are always superseded (one suggestion per kind per
    file). Blocks written before kinds existed (keyed blocks without ``kind``
    or the unkeyed/legacy markers) are only replaced when their body identifies
    them as an older version of this suggestion, so unrelated guidance stays.
    """
    bounds: list[tuple[int, int]] = []
    for match, block_bounds in _iter_keyed_blocks(text):
        old_key = match.group("key")
        if old_key == key:
            continue
        old_kind = match.group("kind") or ""
        if old_kind == kind:
            bounds.append(block_bounds)
            continue
        if not old_kind:
            inner = text[
                block_bounds[0] + len(match.group(0)): block_bounds[1] - len(f"<!-- ease:end:{old_key} -->")
            ]
            if _bodies_similar(inner, new_inner):
                bounds.append(block_bounds)
    for begin_marker, end_marker in (
        (BLOCK_BEGIN, BLOCK_END),
        (LEGACY_BLOCK_BEGIN, LEGACY_BLOCK_END),
    ):
        legacy = _find_block(text, begin_marker, end_marker)
        if legacy is None:
            continue
        inner = text[legacy[0] + len(begin_marker): legacy[1] - len(end_marker)]
        if _bodies_similar(inner, new_inner):
            bounds.append(legacy)
    return bounds


def upsert_guidance_block(
    text: str,
    lines: list[str],
    *,
    key: str | None = None,
    kind: str | None = None,
) -> str:
    """Insert or replace one EASE guidance block at the end of ``text``.

    With ``key`` set, the block is scoped to a single suggestion (its guidance
    hash): only that suggestion's block is replaced, so several suggestions can
    coexist in one file. With ``kind`` (the suggestion category) set, any older
    block of the same kind is superseded by this suggestion, so files never
    accumulate stale variants of one category; kindless blocks from older
    formats are migrated when their body matches. When an unkeyed block already
    carries the same body, nothing is appended so generation stays idempotent.

    Without ``key`` the historical single-block behaviour is kept: the unkeyed
    or legacy block is replaced in place, or appended when missing.
    """
    begin, end_marker = block_markers(key, kind)
    block = "\n".join([begin, *lines, end_marker])
    new_inner = "\n".join(lines)

    def replace(bounds: tuple[int, int], rendered: str) -> str:
        start, stop = bounds
        tail = text[stop:].lstrip("\n")
        body = text[:start].rstrip("\n")
        new = f"{body}\n\n{rendered}" if body else rendered
        if tail:
            new = f"{new}\n\n{tail}"
        return new if new.endswith("\n") else new + "\n"

    def remove(current: str, bounds: tuple[int, int]) -> str:
        start, stop = bounds
        head = current[:start].rstrip("\n")
        tail = current[stop:].lstrip("\n")
        joined = f"{head}\n\n{tail}" if head and tail else (head or tail)
        if not joined:
            return ""
        return joined if joined.endswith("\n") else joined + "\n"

    bounds = _find_block(text, begin, end_marker)
    if bounds is not None:
        return replace(bounds, block)

    if key is None:
        # Keep the historical in-place update of legacy agentclinic blocks.
        legacy = _find_block(text, LEGACY_BLOCK_BEGIN, LEGACY_BLOCK_END)
        if legacy is not None:
            legacy_block = "\n".join([LEGACY_BLOCK_BEGIN, *lines, LEGACY_BLOCK_END])
            return replace(legacy, legacy_block)
    else:
        # A keyed block for this suggestion written before kinds existed is
        # upgraded in place instead of being duplicated.
        for match, block_bounds in _iter_keyed_blocks(text):
            if match.group("key") == key:
                return replace(block_bounds, block)

        # An unkeyed block carrying the same body already represents this
        # suggestion; leave it alone instead of appending a duplicate.
        for legacy_begin, legacy_end in (
            (LEGACY_BLOCK_BEGIN, LEGACY_BLOCK_END),
            (BLOCK_BEGIN, BLOCK_END),
        ):
            legacy = _find_block(text, legacy_begin, legacy_end)
            if legacy is None:
                continue
            inner = text[legacy[0] + len(legacy_begin): legacy[1] - len(legacy_end)]
            if _normalized_body(inner) == _normalized_body(new_inner):
                return text

        if kind:
            for stale in sorted(
                _superseded_bounds(text, key=key, kind=kind, new_inner=new_inner),
                reverse=True,
            ):
                text = remove(text, stale)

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
    key: str | None = None,
    kind: str | None = None,
) -> bytes:
    """Apply the EASE guidance block and encode with the original newline style.

    Generation and write-back both call this helper so ``after_sha256`` always
    matches the bytes the writer produces.
    """
    if newline not in ("\n", "\r\n"):
        raise ValueError(f"unsupported newline style: {newline!r}")
    normalized = normalize_newlines(text)
    rendered = upsert_guidance_block(normalized, lines, key=key, kind=kind)
    if newline == "\r\n":
        rendered = rendered.replace("\n", "\r\n")
    data = rendered.encode("utf-8")
    return (codecs.BOM_UTF8 + data) if bom else data
