from __future__ import annotations

import codecs
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from evolva.project.diff import detect_newline, normalize_newlines
from evolva.project.manifest import ProjectSpec
from evolva.project.safety import PathGuard, UnsafePathError

MAX_SURFACE_BYTES = 256_000
MARKDOWN_SUFFIXES = frozenset({".md", ".markdown", ".mdx"})
MAX_ANCHORS_PER_FILE = 500

_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
_FENCE_RE = re.compile(r"^[ \t]*(```|~~~)")
_INLINE_MD_RE = re.compile(r"[`*_~\[\]()#]")
_SLUG_STRIP_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff\s-]+")

# Write-back appends a Markdown guidance block, so only plain-text surfaces are
# safe. Code files (``.ts``/``.js``/``.py``) and structured data (``.json``/
# ``.yaml``) must be rejected instead of corrupted at end-of-file.
WRITEBACK_SUFFIXES = frozenset({".md", ".markdown", ".mdx", ".txt", ".prompt"})


def is_writeback_supported(rel_path: str) -> bool:
    """Whether ``rel_path`` can safely receive an appended guidance block."""
    return Path(rel_path).suffix.lower() in WRITEBACK_SUFFIXES


@dataclass(frozen=True)
class SurfaceFile:
    """A readable file declared under ``surfaces`` in project.yaml."""

    key: str
    rel_path: str
    path: Path
    text: str
    sha256: str = ""
    newline: str = "\n"
    bom: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "key": self.key,
            "path": self.rel_path,
            "bytes": len(self.text.encode("utf-8")),
            "lines": self.text.count("\n") + 1,
            "sha256": self.sha256,
            "newline": self.newline,
            "bom": self.bom,
            "writable": is_writeback_supported(self.rel_path),
        }


@dataclass(frozen=True)
class Anchor:
    """A deterministic section anchor inside a surface file."""

    key: str
    rel_path: str
    line_start: int
    line_end: int
    selector: str
    slug: str
    title: str
    level: int | None = None
    content_hash: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "key": self.key,
            "file": self.rel_path,
            "rel_path": self.rel_path,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "selector": self.selector,
            "slug": self.slug,
            "title": self.title,
            "level": self.level,
            "content_hash": self.content_hash,
        }


def _section_hash(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _slugify(title: str) -> str:
    text = _INLINE_MD_RE.sub("", title).strip().lower()
    text = _SLUG_STRIP_RE.sub("-", text)
    return re.sub(r"[-\s]+", "-", text).strip("-") or "section"


def _frontmatter_end(lines: list[str], *, enabled: bool) -> int:
    if not enabled or not lines or lines[0].strip() != "---":
        return 0
    for index in range(1, len(lines)):
        if lines[index].strip() in {"---", "..."}:
            return index + 1
    return 0


def _markdown_headings(lines: list[str], start: int) -> list[tuple[int, int, str]]:
    """Return ``(zero-based line index, level, title)`` for ATX headings.

    Headings inside fenced code blocks are ignored so code samples do not
    become fake anchors.
    """
    headings: list[tuple[int, int, str]] = []
    in_fence = False
    fence_marker = ""
    for index in range(start, len(lines)):
        line = lines[index]
        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
                fence_marker = ""
            continue
        if in_fence:
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            title = heading.group(2).strip()
            if title:
                headings.append((index, len(heading.group(1)), title))
    return headings


def _heading_anchors(file: SurfaceFile, lines: list[str], headings: list[tuple[int, int, str]]) -> list[Anchor]:
    anchors: list[Anchor] = []
    seen_slugs: dict[str, int] = {}
    for position, (index, level, title) in enumerate(headings):
        next_index = headings[position + 1][0] if position + 1 < len(headings) else len(lines)
        base = _slugify(title)
        count = seen_slugs.get(base, 0) + 1
        seen_slugs[base] = count
        slug = base if count == 1 else f"{base}-{count}"
        section_text = "\n".join(lines[index:next_index])
        anchors.append(
            Anchor(
                key=file.key,
                rel_path=file.rel_path,
                line_start=index + 1,
                line_end=max(index + 1, next_index),
                selector=f"h{level}#{slug}",
                slug=slug,
                title=title,
                level=level,
                content_hash=_section_hash(section_text),
            )
        )
    return anchors


def _paragraph_anchors(file: SurfaceFile, lines: list[str], start: int) -> list[Anchor]:
    blocks: list[tuple[int, int]] = []
    cursor = start
    while cursor < len(lines):
        while cursor < len(lines) and not lines[cursor].strip():
            cursor += 1
        if cursor >= len(lines):
            break
        block_start = cursor
        while cursor < len(lines) and lines[cursor].strip():
            cursor += 1
        blocks.append((block_start, cursor))

    anchors: list[Anchor] = []
    for number, (block_start, block_end) in enumerate(blocks, start=1):
        block = lines[block_start:block_end]
        title = _INLINE_MD_RE.sub("", block[0]).strip()[:80] or f"block {number}"
        anchors.append(
            Anchor(
                key=file.key,
                rel_path=file.rel_path,
                line_start=block_start + 1,
                line_end=block_end,
                selector=f"para:{number}",
                slug=f"para-{number}",
                title=title,
                level=None,
                content_hash=_section_hash("\n".join(block)),
            )
        )
    return anchors


def scan_file_anchors(file: SurfaceFile, *, max_anchors_per_file: int | None = MAX_ANCHORS_PER_FILE) -> list[Anchor]:
    """Split one surface file into deterministic heading or paragraph anchors."""
    lines = file.text.split("\n")
    is_markdown = Path(file.rel_path).suffix.lower() in MARKDOWN_SUFFIXES
    start = _frontmatter_end(lines, enabled=is_markdown)
    if is_markdown:
        headings = _markdown_headings(lines, start)
        anchors = _heading_anchors(file, lines, headings) if headings else _paragraph_anchors(file, lines, start)
    else:
        anchors = _paragraph_anchors(file, lines, 0)
    if max_anchors_per_file is not None:
        anchors = anchors[:max_anchors_per_file]
    return anchors


def scan_anchor_report(spec: ProjectSpec, *, max_bytes: int = MAX_SURFACE_BYTES, max_anchors: int | None = None) -> dict[str, object]:
    """Return file/line anchors for every readable declared surface."""
    files = scan_surfaces(spec, max_bytes=max_bytes)
    out: list[dict[str, object]] = []
    total = 0
    truncated = False
    for file in files:
        anchors = scan_file_anchors(file)
        if max_anchors is not None and total + len(anchors) > max_anchors:
            anchors = anchors[: max(0, max_anchors - total)]
            truncated = True
        total += len(anchors)
        out.append(
            {
                "key": file.key,
                "path": file.rel_path,
                "sha256": file.sha256,
                "lines": file.text.count("\n") + 1,
                "anchors": [anchor.to_dict() for anchor in anchors],
            }
        )
    return {
        "surfaces": surface_names(spec),
        "files": out,
        "anchor_count": total,
        "truncated": truncated,
    }


def scan_surfaces(spec: ProjectSpec, *, max_bytes: int = MAX_SURFACE_BYTES) -> list[SurfaceFile]:
    """Return readable surface files, sorted by surface key then path.

    Scanning is read-only and confined to ``spec.root``. Paths that escape the
    root, hit ``safety.deny_paths``, exceed ``max_bytes`` or are not valid UTF-8
    are skipped rather than raising.
    """
    guard = PathGuard(spec.root, spec.safety.get("deny_paths", []))
    root = spec.root.resolve()
    seen: set[Path] = set()
    out: list[SurfaceFile] = []
    for key, patterns in spec.surfaces.items():
        for pattern in patterns:
            try:
                matches = sorted(root.glob(pattern))
            except (OSError, ValueError):
                continue
            for match in matches:
                if not match.is_file():
                    continue
                try:
                    rel_path = match.resolve().relative_to(root).as_posix()
                    path = guard.resolve(rel_path)
                except (UnsafePathError, ValueError):
                    continue
                if path in seen:
                    continue
                try:
                    if path.stat().st_size > max_bytes:
                        continue
                    data = path.read_bytes()
                    bom = data.startswith(codecs.BOM_UTF8)
                    decoded = data.decode("utf-8-sig" if bom else "utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                seen.add(path)
                out.append(
                    SurfaceFile(
                        key=key,
                        rel_path=rel_path,
                        path=path,
                        text=normalize_newlines(decoded),
                        sha256=hashlib.sha256(data).hexdigest(),
                        newline=detect_newline(decoded),
                        bom=bom,
                    )
                )
    return out


def surface_names(spec: ProjectSpec) -> dict[str, list[str]]:
    """Return declared surface globs grouped by key for API/UI preview."""
    return {key: list(patterns) for key, patterns in spec.surfaces.items()}
