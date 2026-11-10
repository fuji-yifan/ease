from __future__ import annotations

from pathlib import Path


class UnsafePathError(ValueError):
    """Raised when a project-relative path escapes the root or hits a deny rule."""


class PathGuard:
    """Read-only path guard confined to a project root.

    EASE never writes back to the inspected project. This guard exists so
    that surface scanning and suggestion generation cannot be tricked into
    reading files outside the declared root or inside deny paths (``.git`` and
    friends).
    """

    def __init__(self, root: str | Path, deny_paths: list[str] | tuple[str, ...] = ()):
        self.root = Path(root).expanduser().resolve()
        self.deny_paths = tuple(str(item).strip() for item in deny_paths if str(item).strip())

    def resolve(self, relative: str | Path) -> Path:
        candidate = Path(relative)
        if candidate.is_absolute():
            raise UnsafePathError(f"absolute paths are not allowed: {relative}")
        target = (self.root / candidate).resolve()
        try:
            rel = target.relative_to(self.root)
        except ValueError as exc:
            raise UnsafePathError(f"path escapes project root: {relative}") from exc
        for part in rel.parts:
            if part in self.deny_paths:
                raise UnsafePathError(f"path hits deny rule {part!r}: {relative}")
        return target

    def relative(self, path: str | Path) -> str:
        target = Path(path).expanduser().resolve()
        try:
            return target.relative_to(self.root).as_posix()
        except ValueError as exc:
            raise UnsafePathError(f"path is outside project root: {path}") from exc

    def is_safe(self, relative: str | Path) -> bool:
        try:
            self.resolve(relative)
        except UnsafePathError:
            return False
        return True
