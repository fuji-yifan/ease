from __future__ import annotations

import base64
import hashlib
import os
import stat
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evolva.storage import atomic_write_json, read_json


FILE_CHECKPOINT_SCHEMA = "file-checkpoint.v1"


@dataclass(frozen=True)
class RewindReport:
    run_id: str
    restored: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.conflicts and not self.errors

    def render(self) -> str:
        lines = [f"File rewind `{self.run_id}`: {'ok' if self.ok else 'incomplete'}"]
        lines.extend(f"- restored: {path}" for path in self.restored)
        lines.extend(f"- conflict: {path}" for path in self.conflicts)
        lines.extend(f"- error: {error}" for error in self.errors)
        if not self.restored and self.ok:
            lines.append("- no file changes to restore")
        return "\n".join(lines)


class FileCheckpointStore:
    """Persistent, conflict-checked preimages for governed file mutations."""

    def __init__(self, directory: Path, root: Path, *, max_file_bytes: int = 5_000_000):
        self.directory = directory
        self.root = root.resolve()
        self.max_file_bytes = max(1, int(max_file_bytes))
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            self.directory.chmod(0o700)
        except OSError:
            pass

    def path_for(self, run_id: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in run_id).strip("_")
        if not safe:
            raise ValueError("run_id cannot be empty")
        return self.directory / f"{safe}.json"

    def record_before(self, run_id: str, path: str | Path) -> dict[str, Any]:
        target, relative = self._resolve(path)
        payload = self._load_or_create(run_id)
        files = payload["files"]
        if relative in files:
            return dict(files[relative])
        exists = target.is_file()
        size = target.stat().st_size if exists else 0
        if size > self.max_file_bytes:
            raise ValueError(f"File checkpoint exceeds {self.max_file_bytes} bytes: {relative}")
        data = target.read_bytes() if exists else b""
        if len(data) > self.max_file_bytes:
            raise ValueError(f"File checkpoint exceeds {self.max_file_bytes} bytes: {relative}")
        mode = stat.S_IMODE(target.stat().st_mode) & 0o777 if exists else 0o644
        entry = {
            "path": relative,
            "before_exists": exists,
            "before_sha256": self._digest(data) if exists else "",
            "before_data": base64.b64encode(data).decode("ascii"),
            "before_mode": mode,
            "after_exists": exists,
            "after_sha256": self._digest(data) if exists else "",
            "updated_at": time.time(),
        }
        files[relative] = entry
        payload["updated_at"] = time.time()
        self._write(run_id, payload)
        return dict(entry)

    def record_after(self, run_id: str, path: str | Path) -> dict[str, Any]:
        target, relative = self._resolve(path)
        payload = self._load_or_create(run_id)
        if relative not in payload["files"]:
            self.record_before(run_id, target)
            payload = self._load(run_id)
        exists = target.is_file()
        entry = payload["files"][relative]
        entry["after_exists"] = exists
        entry["after_sha256"] = self._digest_file(target) if exists else ""
        entry["updated_at"] = time.time()
        payload["updated_at"] = time.time()
        self._write(run_id, payload)
        return dict(entry)

    def list(self, *, limit: int = 20) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        paths = sorted(self.directory.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True)
        for path in paths:
            payload = read_json(path, {})
            if not self._valid(payload):
                continue
            files = payload.get("files", {})
            changed = [entry for entry in files.values() if isinstance(entry, dict) and self._changed(entry)] if isinstance(files, dict) else []
            if not changed:
                continue
            rows.append(
                {
                    "run_id": str(payload.get("run_id") or path.stem),
                    "created_at": payload.get("created_at"),
                    "updated_at": payload.get("updated_at"),
                    "files": len(changed),
                    "paths": [str(entry.get("path", "")) for entry in changed],
                }
            )
            if len(rows) >= max(1, int(limit)):
                break
        return rows

    def preview(self, run_id: str) -> dict[str, Any]:
        payload = self._load(self.resolve_run_id(run_id))
        files = []
        for entry in payload["files"].values():
            if not isinstance(entry, dict):
                continue
            if not self._changed(entry):
                continue
            files.append(
                {
                    "path": entry["path"],
                    "before_exists": bool(entry.get("before_exists")),
                    "before_sha256": entry.get("before_sha256", ""),
                    "after_exists": bool(entry.get("after_exists")),
                    "after_sha256": entry.get("after_sha256", ""),
                }
            )
        return {"run_id": payload["run_id"], "files": files, "created_at": payload.get("created_at")}

    def restore(self, run_id: str, *, force: bool = False) -> RewindReport:
        resolved = self.resolve_run_id(run_id)
        payload = self._load(resolved)
        restored: list[str] = []
        conflicts: list[str] = []
        errors: list[str] = []
        operations: list[tuple[str, Path, bool, bytes, int]] = []
        for entry in payload["files"].values():
            if not isinstance(entry, dict):
                continue
            if not self._changed(entry):
                continue
            relative = str(entry.get("path") or "")
            try:
                if not relative:
                    raise ValueError("checkpoint entry has no path")
                target, _ = self._resolve(relative)
                current_exists = target.is_file()
                current_sha = self._digest_file(target) if current_exists else ""
                expected_exists = bool(entry.get("after_exists"))
                expected_sha = str(entry.get("after_sha256") or "")
                if not force and (current_exists != expected_exists or current_sha != expected_sha):
                    conflicts.append(relative)
                    continue
                before_exists = bool(entry.get("before_exists"))
                data = base64.b64decode(str(entry.get("before_data") or ""), validate=True) if before_exists else b""
                if len(data) > self.max_file_bytes:
                    raise ValueError(f"checkpoint preimage exceeds {self.max_file_bytes} bytes")
                mode = int(entry.get("before_mode", 0o644)) & 0o777
                operations.append((relative, target, before_exists, data, mode))
            except Exception as exc:
                errors.append(f"{relative}: {exc}")
        if not conflicts and not errors:
            for relative, target, before_exists, data, mode in operations:
                try:
                    if before_exists:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        self._atomic_restore(target, data, mode)
                    elif target.exists():
                        target.unlink()
                    restored.append(relative)
                except Exception as exc:
                    errors.append(f"{relative}: {exc}")
                    break
        payload["last_restore_at"] = time.time()
        payload["last_restore_force"] = bool(force)
        self._write(resolved, payload)
        return RewindReport(resolved, restored, conflicts, errors)

    def resolve_run_id(self, run_id: str) -> str:
        if run_id not in {"", "latest"}:
            return run_id
        rows = self.list(limit=1)
        if not rows:
            raise ValueError("No file checkpoints are available")
        return str(rows[0]["run_id"])

    def _load_or_create(self, run_id: str) -> dict[str, Any]:
        path = self.path_for(run_id)
        if path.exists():
            return self._load(run_id)
        now = time.time()
        return {
            "schema_version": FILE_CHECKPOINT_SCHEMA,
            "run_id": run_id,
            "created_at": now,
            "updated_at": now,
            "files": {},
        }

    def _load(self, run_id: str) -> dict[str, Any]:
        payload = read_json(self.path_for(run_id), {})
        if not self._valid(payload):
            raise ValueError(f"Invalid or missing file checkpoint: {run_id}")
        return payload

    def _write(self, run_id: str, payload: dict[str, Any]) -> None:
        path = self.path_for(run_id)
        atomic_write_json(path, payload)
        try:
            path.chmod(0o600)
        except OSError:
            pass

    @staticmethod
    def _atomic_restore(target: Path, data: bytes, mode: int) -> None:
        fd, raw_temp = tempfile.mkstemp(prefix=f".{target.name}.rewind-", dir=target.parent)
        temp = Path(raw_temp)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            temp.chmod(mode)
            os.replace(temp, target)
        finally:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass

    @staticmethod
    def _valid(payload: Any) -> bool:
        return isinstance(payload, dict) and payload.get("schema_version") == FILE_CHECKPOINT_SCHEMA and isinstance(payload.get("files"), dict)

    def _resolve(self, path: str | Path) -> tuple[Path, str]:
        raw = Path(path)
        target = raw.resolve() if raw.is_absolute() else (self.root / raw).resolve()
        try:
            relative = target.relative_to(self.root).as_posix()
        except ValueError as exc:
            raise ValueError(f"File checkpoint path escapes project root: {target}") from exc
        if target.exists() and not target.is_file():
            raise ValueError(f"File checkpoint target is not a regular file: {relative}")
        return target, relative

    @staticmethod
    def _digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def _digest_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _changed(entry: dict[str, Any]) -> bool:
        return bool(entry.get("before_exists")) != bool(entry.get("after_exists")) or str(entry.get("before_sha256") or "") != str(entry.get("after_sha256") or "")
