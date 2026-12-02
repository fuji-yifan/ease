from __future__ import annotations

import base64
import codecs
import hashlib
import json
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from evolva.project.diff import (
    detect_newline,
    diff_stats,
    encode_guidance_text,
    guidance_block_key,
    normalize_newlines,
    unified_diff,
)
from evolva.project.manifest import ProjectSpec
from evolva.project.safety import PathGuard, UnsafePathError
from evolva.project.scanner import MAX_SURFACE_BYTES, is_writeback_supported, scan_surfaces
from evolva.storage import atomic_write_bytes

SNAPSHOT_SCHEMA = "ease-change-snapshot.v1"
_GUIDANCE_FALLBACK_HEADER = "## EASE 评测建议"


class WriteBackError(RuntimeError):
    """A user-facing failure while planning, applying or rolling back a change."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        detail: dict[str, Any] | None = None,
        status_code: int = 409,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail or {}
        self.status_code = status_code


@dataclass(frozen=True)
class PlannedFile:
    rel_path: str
    anchor: str
    target: Path
    before: bytes
    after: bytes
    mode: int
    block_lines: list[str]
    newline: str
    bom: bool
    diff: str
    hunks: list[dict[str, int]]
    added_lines: int
    removed_lines: int

    def to_payload(self, *, include_diff: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "path": self.rel_path,
            "anchor": self.anchor,
            "before_sha256": _sha256(self.before),
            "after_sha256": _sha256(self.after),
            "newline": self.newline,
            "bom": self.bom,
            "hunks": self.hunks,
            "added_lines": self.added_lines,
            "removed_lines": self.removed_lines,
        }
        if include_diff:
            payload["diff"] = self.diff
        return payload


@dataclass(frozen=True)
class ApplyPlan:
    candidate_id: str
    root: Path
    deny_paths: tuple[str, ...]
    files: tuple[PlannedFile, ...]


@dataclass(frozen=True)
class RollbackResult:
    restored: list[str]
    conflicts: list[str]
    errors: list[str]

    @property
    def ok(self) -> bool:
        return not self.conflicts and not self.errors


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_apply_plan(
    spec: ProjectSpec,
    candidate: dict[str, Any],
    *,
    max_bytes: int = MAX_SURFACE_BYTES,
) -> ApplyPlan:
    """Validate a candidate against the live project and build a write plan."""
    files = candidate.get("files")
    if not isinstance(files, list) or not files:
        raise WriteBackError("NO_WRITABLE_FILES", "候选没有可写回的文件")

    surfaces = scan_surfaces(spec)
    by_rel_path = {item.rel_path: item for item in surfaces}
    guard = PathGuard(spec.root, spec.safety.get("deny_paths", []))
    root = spec.root.resolve()
    seen: set[str] = set()
    planned: list[PlannedFile] = []

    for entry in files:
        if not isinstance(entry, dict):
            raise WriteBackError("NO_WRITABLE_FILES", "候选文件条目格式不正确")
        rel_path = str(entry.get("path") or "").strip()
        if not rel_path:
            raise WriteBackError("PATH_REJECTED", "候选文件缺少路径", status_code=403)
        if rel_path in seen:
            raise WriteBackError("WRITE_CONFLICT", f"候选重复声明同一文件：{rel_path}")
        seen.add(rel_path)

        try:
            target = guard.resolve(rel_path)
        except UnsafePathError as exc:
            raise WriteBackError(
                "PATH_REJECTED", str(exc), detail={"path": rel_path}, status_code=403
            ) from exc
        _assert_no_symlink(root, rel_path)

        surface = by_rel_path.get(rel_path)
        if surface is None:
            raise WriteBackError(
                "WRITE_CONFLICT",
                f"文件不在项目 surfaces 声明范围内：{rel_path}",
                detail={"path": rel_path},
            )
        anchor = str(entry.get("anchor") or surface.key)
        if anchor != surface.key:
            raise WriteBackError(
                "WRITE_CONFLICT",
                f"候选 anchor 与当前 surfaces 不一致：{rel_path}",
                detail={"path": rel_path, "expected": surface.key, "actual": anchor},
            )
        if not is_writeback_supported(rel_path):
            raise WriteBackError(
                "UNSUPPORTED_SURFACE_KIND",
                f"不支持写回该类型文件（仅支持 Markdown/纯文本）：{rel_path}",
                detail={"path": rel_path},
            )

        before_sha = str(entry.get("before_sha256") or "")
        after_sha = str(entry.get("after_sha256") or "")
        if not before_sha or not after_sha:
            raise WriteBackError("STALE_CANDIDATE", "候选缺少内容指纹，请重新生成建议")

        if not target.is_file():
            raise WriteBackError(
                "WRITE_CONFLICT", f"文件不存在：{rel_path}", detail={"path": rel_path}
            )
        try:
            before = target.read_bytes()
        except OSError as exc:
            raise WriteBackError(
                "WRITE_CONFLICT", f"无法读取文件：{rel_path}", detail={"path": rel_path}
            ) from exc
        if len(before) > max_bytes:
            raise WriteBackError("WRITE_CONFLICT", f"文件超出可写大小上限：{rel_path}")

        bom = before.startswith(codecs.BOM_UTF8)
        try:
            decoded = before.decode("utf-8-sig" if bom else "utf-8")
        except UnicodeDecodeError as exc:
            raise WriteBackError("UNSUPPORTED_ENCODING", f"文件不是 UTF-8：{rel_path}") from exc
        newline = detect_newline(decoded)
        if newline not in ("\n", "\r\n"):
            raise WriteBackError(
                "UNSUPPORTED_NEWLINES",
                f"文件换行风格不支持写回（{newline}）：{rel_path}",
                detail={"path": rel_path},
            )

        block_lines = _block_lines(entry, candidate)
        # Suggestions generated before per-suggestion blocks carry no key; derive
        # it from their guidance so the same scoped block logic still applies.
        block_key = str(entry.get("block_key") or "").strip() or guidance_block_key(
            str(candidate.get("guidance") or "")
        )
        # The kind lets a newer suggestion of the same category supersede older
        # blocks instead of accumulating them in the file.
        block_kind = (
            str(entry.get("block_kind") or candidate.get("category") or "").strip() or None
        )
        text = normalize_newlines(decoded)
        after = encode_guidance_text(
            text, block_lines, newline=newline, bom=bom, key=block_key, kind=block_kind
        )
        if _sha256(before) == before_sha and _sha256(after) != after_sha:
            # Planned against this exact file: the stored after-image must match
            # the deterministic rendering, otherwise the candidate is stale.
            raise WriteBackError(
                "WRITE_CONFLICT",
                f"候选内容与当前项目版本不一致：{rel_path}",
                detail={"path": rel_path},
            )
        # When the file changed after generation (e.g. a sibling suggestion was
        # written back first), the guidance block is rebased onto the current
        # content instead of rejecting the suggestion: block upsert only adds or
        # replaces EASE's own block and never touches the rest of the file. The
        # snapshot records the current pre-image, so rollback stays correct.
        if after == before:
            # This file already carries the suggestion; skip it and keep any
            # remaining files writable.
            continue

        new_text = normalize_newlines(after.decode("utf-8-sig" if bom else "utf-8"))
        diff = unified_diff(rel_path, text, new_text)
        stats = diff_stats(diff)
        mode = stat.S_IMODE(target.stat().st_mode)
        planned.append(
            PlannedFile(
                rel_path=rel_path,
                anchor=surface.key,
                target=target,
                before=before,
                after=after,
                mode=mode,
                block_lines=block_lines,
                newline=newline,
                bom=bom,
                diff=diff,
                hunks=stats["hunks"],
                added_lines=stats["added_lines"],
                removed_lines=stats["removed_lines"],
            )
        )

    if not planned:
        raise WriteBackError("NO_CHANGES", "源码已包含该建议，无需写回")
    return ApplyPlan(
        candidate_id=str(candidate.get("id") or ""),
        root=root,
        deny_paths=tuple(spec.safety.get("deny_paths", [])),
        files=tuple(planned),
    )


def write_snapshot(plan: ApplyPlan, snapshot_dir: Path, change_id: str) -> dict[str, Any]:
    """Persist the pre-image of every planned file before any mutation."""
    snapshot_dir = Path(snapshot_dir)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(snapshot_dir, 0o700)
    except OSError:
        pass
    files = [
        {
            "path": item.rel_path,
            "before_exists": True,
            "before_sha256": _sha256(item.before),
            "before_mode": item.mode,
            "before_data": base64.b64encode(item.before).decode("ascii"),
            "after_exists": True,
            "after_sha256": _sha256(item.after),
        }
        for item in plan.files
    ]
    snapshot: dict[str, Any] = {
        "schema_version": SNAPSHOT_SCHEMA,
        "change_id": change_id,
        "root": str(plan.root),
        "created_at": time.time(),
        "files": files,
    }
    data = json.dumps(snapshot, ensure_ascii=False, indent=2).encode("utf-8")
    atomic_write_bytes(snapshot_dir / "snapshot.json", data, 0o600)
    return snapshot


def apply_plan(plan: ApplyPlan, *, snapshot: dict[str, Any], snapshot_dir: Path) -> list[str]:
    """Write every planned file, restoring already-written files on failure."""
    written: list[str] = []
    try:
        for item in plan.files:
            atomic_write_bytes(item.target, item.after, item.mode)
            written.append(item.rel_path)
            actual = _sha256(item.target.read_bytes())
            if actual != _sha256(item.after):
                raise OSError(f"写后校验失败：{item.rel_path}")
    except Exception as exc:  # noqa: BLE001 - any write failure must roll back
        result = _restore(
            snapshot,
            root=plan.root,
            deny_paths=plan.deny_paths,
            force=True,
            only=set(written),
        )
        raise WriteBackError(
            "WRITE_FAILED",
            f"写回失败：{exc}",
            detail={"restored": result.restored, "conflicts": result.conflicts, "errors": result.errors},
            status_code=500,
        ) from exc
    return written


def load_snapshot(snapshot_dir: str | Path) -> dict[str, Any]:
    path = Path(snapshot_dir) / "snapshot.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WriteBackError("ROLLBACK_NOT_APPLIED", f"快照不可读：{path}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != SNAPSHOT_SCHEMA:
        raise WriteBackError("ROLLBACK_NOT_APPLIED", f"快照格式不支持：{path}")
    if not isinstance(payload.get("files"), list):
        raise WriteBackError("ROLLBACK_NOT_APPLIED", f"快照缺少文件列表：{path}")
    return payload


def rollback_snapshot(
    spec: ProjectSpec,
    change: dict[str, Any],
    *,
    snapshot_dir: str | Path,
    force: bool = False,
) -> RollbackResult:
    snapshot = load_snapshot(snapshot_dir)
    recorded_root = Path(str(snapshot.get("root") or "")).resolve()
    if recorded_root != spec.root.resolve():
        raise WriteBackError("ROLLBACK_NOT_APPLIED", "快照所属项目与当前项目不一致")
    return _restore(
        snapshot,
        root=spec.root.resolve(),
        deny_paths=tuple(spec.safety.get("deny_paths", [])),
        force=force,
    )


def _restore(
    snapshot: dict[str, Any],
    *,
    root: Path,
    deny_paths: tuple[str, ...],
    force: bool,
    only: set[str] | None = None,
) -> RollbackResult:
    guard = PathGuard(root, deny_paths)
    conflicts: list[str] = []
    errors: list[str] = []
    planned: list[tuple[dict[str, Any], Path]] = []

    for item in snapshot["files"]:
        if not isinstance(item, dict):
            errors.append("<invalid>")
            continue
        rel_path = str(item.get("path") or "")
        if not rel_path:
            errors.append("<missing-path>")
            continue
        if only is not None and rel_path not in only:
            continue
        try:
            target = guard.resolve(rel_path)
        except UnsafePathError as exc:
            errors.append(f"{rel_path}: {exc}")
            continue
        if not force:
            if not target.is_file():
                conflicts.append(rel_path)
                continue
            try:
                current = target.read_bytes()
            except OSError:
                conflicts.append(rel_path)
                continue
            if _sha256(current) != str(item.get("after_sha256") or ""):
                conflicts.append(rel_path)
                continue
        planned.append((item, target))

    if conflicts or errors:
        return RollbackResult(restored=[], conflicts=conflicts, errors=errors)

    restored: list[str] = []
    for item, target in planned:
        rel_path = str(item["path"])
        if item.get("before_exists", True):
            before = base64.b64decode(str(item.get("before_data") or ""))
            mode = item.get("before_mode")
            atomic_write_bytes(target, before, int(mode) if mode is not None else None)
        else:
            try:
                target.unlink()
            except FileNotFoundError:
                pass
        restored.append(rel_path)
    return RollbackResult(restored=restored, conflicts=[], errors=[])


def _assert_no_symlink(root: Path, rel_path: str) -> None:
    current = root
    for part in Path(rel_path).parts:
        current = current / part
        if current.is_symlink():
            raise WriteBackError(
                "PATH_REJECTED",
                f"文件路径包含符号链接，拒绝写回：{rel_path}",
                detail={"path": rel_path},
                status_code=403,
            )


def _block_lines(entry: dict[str, Any], candidate: dict[str, Any]) -> list[str]:
    lines = entry.get("block_lines")
    if isinstance(lines, list) and all(isinstance(item, str) for item in lines):
        return list(lines)
    guidance = str(candidate.get("guidance") or "")
    return ["", _GUIDANCE_FALLBACK_HEADER, "", *guidance.splitlines(), ""]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
