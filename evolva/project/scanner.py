from __future__ import annotations

import codecs
import hashlib
from dataclasses import dataclass
from pathlib import Path

from evolva.project.diff import detect_newline, normalize_newlines
from evolva.project.manifest import ProjectSpec
from evolva.project.safety import PathGuard, UnsafePathError

MAX_SURFACE_BYTES = 256_000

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
