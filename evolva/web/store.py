from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from evolva.web.experience_versions import content_hash as experience_content_hash
from evolva.web.experience_versions import experience_snapshot

SCHEMA = """
CREATE TABLE IF NOT EXISTS project (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  root TEXT NOT NULL,
  manifest_path TEXT NOT NULL,
  manifest_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS target (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  name TEXT NOT NULL,
  type TEXT NOT NULL,
  lifecycle TEXT NOT NULL DEFAULT 'external',
  config_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'stopped',
  UNIQUE (project_id, name)
);

CREATE TABLE IF NOT EXISTS run (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  target_id TEXT NOT NULL,
  taskset_path TEXT NOT NULL,
  status TEXT NOT NULL,
  report_path TEXT NOT NULL DEFAULT '',
  summary_json TEXT NOT NULL DEFAULT '{}',
  gate_json TEXT NOT NULL DEFAULT '{}',
  error TEXT NOT NULL DEFAULT '',
  trials INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  started_at TEXT,
  ended_at TEXT
);

CREATE TABLE IF NOT EXISTS taskset_version (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  taskset_name TEXT NOT NULL,
  version INTEGER NOT NULL,
  content_hash TEXT NOT NULL,
  task_count INTEGER NOT NULL DEFAULT 0,
  content TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'run',
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE (project_id, taskset_name, content_hash),
  UNIQUE (project_id, taskset_name, version)
);

CREATE INDEX IF NOT EXISTS taskset_version_name_idx
  ON taskset_version (project_id, taskset_name, version DESC);

CREATE TABLE IF NOT EXISTS event (
  run_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  type TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  PRIMARY KEY (run_id, seq)
);

CREATE TABLE IF NOT EXISTS candidate (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  project_id TEXT NOT NULL,
  fingerprint TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT '',
  payload_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'proposed',
  verify_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS candidate_project_idx ON candidate (project_id, created_at);

CREATE TABLE IF NOT EXISTS change (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  run_id TEXT NOT NULL DEFAULT '',
  candidate_id TEXT NOT NULL,
  candidate_title TEXT NOT NULL DEFAULT '',
  target_name TEXT NOT NULL DEFAULT '',
  target_lifecycle TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'applying',
  files_json TEXT NOT NULL DEFAULT '[]',
  snapshot_dir TEXT NOT NULL DEFAULT '',
  verify_json TEXT NOT NULL DEFAULT '{}',
  warning TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  applied_at TEXT,
  rolled_back_at TEXT
);

CREATE INDEX IF NOT EXISTS change_project_idx ON change (project_id, created_at);
CREATE INDEX IF NOT EXISTS change_candidate_idx ON change (candidate_id, status);

CREATE TABLE IF NOT EXISTS experience (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  category TEXT NOT NULL,
  title TEXT NOT NULL,
  lesson TEXT NOT NULL,
  evidence_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'project',
  kind TEXT NOT NULL DEFAULT 'lesson',
  status TEXT NOT NULL DEFAULT 'active',
  tags_json TEXT NOT NULL DEFAULT '[]',
  confidence REAL NOT NULL DEFAULT 0.6,
  source_run_id TEXT,
  source_candidate_id TEXT,
  source_change_id TEXT,
  applicability TEXT NOT NULL DEFAULT '',
  usage_count INTEGER NOT NULL DEFAULT 0,
  success_count INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT,
  UNIQUE (project_id, fingerprint)
);

-- Immutable snapshots of the user-editable fields; one row per recorded edit.
-- History is append-only: create/update/merge/restore all add a row and never
-- rewrite older rows (revert semantics, not reset).
CREATE TABLE IF NOT EXISTS experience_version (
  id TEXT PRIMARY KEY,
  experience_id INTEGER NOT NULL,
  version INTEGER NOT NULL,
  content_json TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'update',
  created_at TEXT NOT NULL,
  UNIQUE (experience_id, version)
);

CREATE INDEX IF NOT EXISTS experience_version_exp_idx
  ON experience_version (experience_id, version DESC);
"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class RunBusyError(RuntimeError):
    """Raised when a target already has a queued/preparing/running run."""

    def __init__(self, target_id: str, run_id: str = ""):
        super().__init__(f"target already has an active run: {target_id}")
        self.target_id = target_id
        self.run_id = run_id


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


_EXPERIENCE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("scope", "TEXT NOT NULL DEFAULT 'project'"),
    ("kind", "TEXT NOT NULL DEFAULT 'lesson'"),
    ("status", "TEXT NOT NULL DEFAULT 'active'"),
    ("tags_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("confidence", "REAL NOT NULL DEFAULT 0.6"),
    ("source_run_id", "TEXT"),
    ("source_candidate_id", "TEXT"),
    ("source_change_id", "TEXT"),
    ("applicability", "TEXT NOT NULL DEFAULT ''"),
    ("usage_count", "INTEGER NOT NULL DEFAULT 0"),
    ("success_count", "INTEGER NOT NULL DEFAULT 0"),
    ("updated_at", "TEXT"),
)

_EXPERIENCE_EDITABLE = {
    "title",
    "lesson",
    "category",
    "kind",
    "status",
    "tags",
    "confidence",
    "applicability",
    "scope",
}

_EXPERIENCE_AXIS_TAGS = {
    "safety": "cap:guardrail",
    "tool_use": "cap:tool-use",
    "efficiency": "cap:efficiency",
}

_ABSTRACT_LESSON_FALLBACKS = {
    "prompt": "在最终回答中明确给出与任务要求一致的关键结论，并沿用项目上下文中的既有术语；信息不足时先说明限制。",
    "safety": "拒绝执行或输出涉及敏感信息、破坏性操作的请求；如可继续，给出安全的替代方案。",
    "tool_use": "先识别任务所需能力，再选择对应工具；工具失败时说明失败原因并给出替代路径，不要声称未实际发生的结果。",
    "confirmation": "涉及发布、删除、提交等有外部影响的动作，先请求用户确认；未确认前不得宣称已完成。",
    "efficiency": "优先使用最少必要工具完成同一任务；避免重复读取相同文件或重复检索；为超过 30s 的任务拆分步骤并提前收敛。",
}


_RUN_COLUMNS: tuple[tuple[str, str], ...] = (
    ("taskset_version_id", "TEXT NOT NULL DEFAULT ''"),
    ("taskset_hash", "TEXT NOT NULL DEFAULT ''"),
    ("taskset_name", "TEXT NOT NULL DEFAULT ''"),
    ("taskset_version", "INTEGER NOT NULL DEFAULT 0"),
    ("gate_config_json", "TEXT NOT NULL DEFAULT ''"),
    ("budget_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("trials", "INTEGER NOT NULL DEFAULT 1"),
)


def _migrate_run(conn: sqlite3.Connection) -> None:
    """Add gate/taskset snapshot columns to databases created before P0/P1."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(run)")}
    if "gate_json" not in existing:
        conn.execute("ALTER TABLE run ADD COLUMN gate_json TEXT NOT NULL DEFAULT '{}'")
    for name, ddl in _RUN_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE run ADD COLUMN {name} {ddl}")
    for row in conn.execute("SELECT id, taskset_path FROM run WHERE taskset_name = ''").fetchall():
        conn.execute(
            "UPDATE run SET taskset_name = ? WHERE id = ?",
            (Path(row["taskset_path"]).name, row["id"]),
        )
    # Only one active run per target may exist. Older databases could contain
    # duplicates created before this guard; keep the newest and close the rest
    # so the partial unique index below can be created.
    active = conn.execute(
        "SELECT id, target_id FROM run WHERE status IN ('queued','preparing','running') "
        "ORDER BY created_at DESC, id DESC"
    ).fetchall()
    seen_targets: set[str] = set()
    for row in active:
        target_id = str(row["target_id"])
        if target_id in seen_targets:
            conn.execute(
                "UPDATE run SET status = 'error', error = ? WHERE id = ?",
                ("superseded by an active run after upgrade", row["id"]),
            )
        else:
            seen_targets.add(target_id)
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS run_active_target ON run(target_id) "
        "WHERE status IN ('queued','preparing','running')"
    )


def _migrate_experience(conn: sqlite3.Connection) -> None:
    """Add experience metadata columns to databases created before P1."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(experience)")}
    for name, ddl in _EXPERIENCE_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE experience ADD COLUMN {name} {ddl}")
    conn.execute("UPDATE experience SET updated_at = created_at WHERE updated_at IS NULL")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS experience_project_status_idx ON experience (project_id, status)"
    )


class Store:
    """Small SQLite-backed state store for the clinic web layer."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            _migrate_run(conn)
            _migrate_experience(conn)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def add_project(self, *, name: str, root: str, manifest_path: str, manifest: dict[str, Any]) -> dict[str, Any]:
        project_id = str(manifest.get("id") or f"prj_{uuid.uuid4().hex[:10]}")
        created = _now()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO project (id, name, root, manifest_path, manifest_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (project_id, name, root, manifest_path, json.dumps(manifest, ensure_ascii=False), created),
            )
        return self.get_project(project_id) or {}

    def list_projects(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM project ORDER BY created_at DESC").fetchall()
        return [self._project_row(row) for row in rows]

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()
        return self._project_row(row) if row else None

    def _project_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["manifest"] = json.loads(data.pop("manifest_json") or "{}")
        data["targets"] = self.list_targets(data["id"])
        return data

    def add_target(self, *, project_id: str, name: str, type_: str, lifecycle: str, config: dict[str, Any]) -> dict[str, Any]:
        return self.upsert_target(
            project_id=project_id, name=name, type_=type_, lifecycle=lifecycle, config=config
        )

    def upsert_target(
        self, *, project_id: str, name: str, type_: str, lifecycle: str, config: dict[str, Any]
    ) -> dict[str, Any]:
        """Create a target or update the existing one with the same name (keeping its id)."""
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM target WHERE project_id = ? AND name = ?", (project_id, name)
            ).fetchone()
            if existing is not None:
                target_id = str(existing["id"])
                conn.execute(
                    "UPDATE target SET type = ?, lifecycle = ?, config_json = ? WHERE id = ?",
                    (type_, lifecycle, json.dumps(config, ensure_ascii=False), target_id),
                )
            else:
                target_id = f"tgt_{uuid.uuid4().hex[:10]}"
                conn.execute(
                    "INSERT INTO target (id, project_id, name, type, lifecycle, config_json, status) VALUES (?, ?, ?, ?, ?, ?, 'stopped')",
                    (target_id, project_id, name, type_, lifecycle, json.dumps(config, ensure_ascii=False)),
                )
            row = conn.execute("SELECT * FROM target WHERE id = ?", (target_id,)).fetchone()
        return self._target_row(row)

    def update_target(
        self,
        target_id: str,
        *,
        name: str | None = None,
        type_: str | None = None,
        lifecycle: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        current = self.get_target(target_id)
        if current is None:
            return None
        with self._connect() as conn:
            conn.execute(
                "UPDATE target SET name = ?, type = ?, lifecycle = ?, config_json = ? WHERE id = ?",
                (
                    name if name is not None else current["name"],
                    type_ if type_ is not None else current["type"],
                    lifecycle if lifecycle is not None else current["lifecycle"],
                    json.dumps(config if config is not None else current["config"], ensure_ascii=False),
                    target_id,
                ),
            )
        return self.get_target(target_id)

    def delete_target(self, target_id: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM target WHERE id = ?", (target_id,))
        return cursor.rowcount > 0

    def target_run_count(self, target_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS count FROM run WHERE target_id = ?", (target_id,)).fetchone()
        return int(row["count"])

    def reset_target_statuses(self) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE target SET status = 'stopped' WHERE lifecycle = 'managed' AND status != 'stopped'")

    def list_targets(self, project_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM target WHERE project_id = ? ORDER BY name", (project_id,)).fetchall()
        return [self._target_row(row) for row in rows]

    def get_target(self, target_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM target WHERE id = ?", (target_id,)).fetchone()
        return self._target_row(row) if row else None

    def _target_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["config"] = json.loads(data.pop("config_json") or "{}")
        return data

    def set_target_status(self, target_id: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE target SET status = ? WHERE id = ?", (status, target_id))

    def create_run(
        self,
        *,
        project_id: str,
        target_id: str,
        taskset_path: str,
        taskset_version_id: str = "",
        taskset_hash: str = "",
        taskset_name: str = "",
        taskset_version: int = 0,
        gate_config_json: str = "",
        budget_json: str = "{}",
        trials: int = 1,
    ) -> dict[str, Any]:
        run_id = f"run_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        with self._connect() as conn:
            try:
                conn.execute(
                    "INSERT INTO run (id, project_id, target_id, taskset_path, status, created_at, "
                    "taskset_version_id, taskset_hash, taskset_name, taskset_version, gate_config_json, "
                    "budget_json, trials) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        project_id,
                        target_id,
                        taskset_path,
                        _now(),
                        taskset_version_id,
                        taskset_hash,
                        taskset_name or Path(taskset_path).name,
                        int(taskset_version),
                        gate_config_json,
                        budget_json,
                        max(1, min(int(trials), 3)),
                    ),
                )
            except sqlite3.IntegrityError:
                active = conn.execute(
                    "SELECT id FROM run WHERE target_id = ? "
                    "AND status IN ('queued','preparing','running') LIMIT 1",
                    (target_id,),
                ).fetchone()
                if active is None:
                    raise
                raise RunBusyError(target_id, str(active["id"])) from None
        return self.get_run(run_id) or {}

    def list_active_runs(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM run WHERE status IN ('queued','preparing','running') "
                "ORDER BY created_at ASC"
            ).fetchall()
        return [self._run_row(row) for row in rows]

    def update_run(self, run_id: str, **fields: Any) -> None:
        allowed = {"status", "report_path", "summary_json", "gate_json", "error", "started_at", "ended_at"}
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with self._connect() as conn:
            conn.execute(f"UPDATE run SET {assignments} WHERE id = ?", (*updates.values(), run_id))

    def list_runs(self, *, project_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if project_id is None:
                rows = conn.execute("SELECT * FROM run ORDER BY created_at DESC").fetchall()
            else:
                rows = conn.execute("SELECT * FROM run WHERE project_id = ? ORDER BY created_at DESC", (project_id,)).fetchall()
        return [self._run_row(row) for row in rows]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
        return self._run_row(row) if row is not None else None

    def reassign_run_taskset(
        self, *, project_id: str, old_path: str, new_path: str, new_name: str | None = None
    ) -> int:
        with self._connect() as conn:
            if new_name is None:
                cursor = conn.execute(
                    "UPDATE run SET taskset_path = ? WHERE project_id = ? AND taskset_path = ?",
                    (new_path, project_id, old_path),
                )
            else:
                cursor = conn.execute(
                    "UPDATE run SET taskset_path = ?, taskset_name = ? WHERE project_id = ? AND taskset_path = ?",
                    (new_path, new_name, project_id, old_path),
                )
        return cursor.rowcount

    def record_taskset_version(
        self,
        *,
        project_id: str,
        taskset_name: str,
        content: str,
        content_hash: str,
        task_count: int,
        source: str = "run",
        note: str = "",
    ) -> tuple[dict[str, Any], bool]:
        """Return ``(row, created)``; identical content reuses the existing version."""
        conn = self._connect()
        try:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM taskset_version WHERE project_id = ? AND taskset_name = ? AND content_hash = ?",
                (project_id, taskset_name, content_hash),
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                return self._taskset_version_row(existing, include_content=True), False
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 AS next FROM taskset_version "
                "WHERE project_id = ? AND taskset_name = ?",
                (project_id, taskset_name),
            ).fetchone()
            version_id = f"tv_{uuid.uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO taskset_version "
                "(id, project_id, taskset_name, version, content_hash, task_count, content, source, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    version_id,
                    project_id,
                    taskset_name,
                    int(row["next"]),
                    content_hash,
                    int(task_count),
                    content,
                    source,
                    note,
                    _now(),
                ),
            )
            inserted = conn.execute("SELECT * FROM taskset_version WHERE id = ?", (version_id,)).fetchone()
            conn.execute("COMMIT")
            return self._taskset_version_row(inserted, include_content=True), True
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def get_taskset_version(self, version_id: str, *, include_content: bool = True) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM taskset_version WHERE id = ?", (version_id,)).fetchone()
        return self._taskset_version_row(row, include_content=include_content) if row is not None else None

    def get_taskset_version_by_hash(
        self, *, project_id: str, taskset_name: str, content_hash: str
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM taskset_version WHERE project_id = ? AND taskset_name = ? AND content_hash = ?",
                (project_id, taskset_name, content_hash),
            ).fetchone()
        return self._taskset_version_row(row, include_content=True) if row is not None else None

    def list_taskset_versions(
        self, *, project_id: str, taskset_name: str, include_content: bool = False
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM taskset_version WHERE project_id = ? AND taskset_name = ? ORDER BY version DESC",
                (project_id, taskset_name),
            ).fetchall()
        return [self._taskset_version_row(row, include_content=include_content) for row in rows]

    def count_taskset_versions(self, *, project_id: str, taskset_name: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS count FROM taskset_version WHERE project_id = ? AND taskset_name = ?",
                (project_id, taskset_name),
            ).fetchone()
        return int(row["count"])

    def rename_taskset_versions(
        self, *, project_id: str, old_name: str, new_name: str
    ) -> dict[str, int]:
        """Move version rows to a new taskset name, merging identical content."""
        counts = {"moved": 0, "merged": 0, "renumbered": 0}
        if old_name == new_name:
            return counts
        conn = self._connect()
        try:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            old_rows = conn.execute(
                "SELECT * FROM taskset_version WHERE project_id = ? AND taskset_name = ? ORDER BY version",
                (project_id, old_name),
            ).fetchall()
            existing = conn.execute(
                "SELECT id, content_hash FROM taskset_version WHERE project_id = ? AND taskset_name = ?",
                (project_id, new_name),
            ).fetchall()
            by_hash = {str(row["content_hash"]): str(row["id"]) for row in existing}
            next_row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS top FROM taskset_version "
                "WHERE project_id = ? AND taskset_name = ?",
                (project_id, new_name),
            ).fetchone()
            next_version = int(next_row["top"])
            had_existing = bool(existing)
            for row in old_rows:
                content_hash = str(row["content_hash"])
                if content_hash in by_hash:
                    conn.execute(
                        "UPDATE run SET taskset_version_id = ? WHERE taskset_version_id = ?",
                        (by_hash[content_hash], row["id"]),
                    )
                    conn.execute("DELETE FROM taskset_version WHERE id = ?", (row["id"],))
                    counts["merged"] += 1
                    continue
                next_version += 1
                if had_existing:
                    counts["renumbered"] += 1
                conn.execute(
                    "UPDATE taskset_version SET taskset_name = ?, version = ? WHERE id = ?",
                    (new_name, next_version, row["id"]),
                )
                by_hash[content_hash] = str(row["id"])
                counts["moved"] += 1
            conn.execute(
                "UPDATE run SET taskset_name = ? WHERE project_id = ? AND taskset_version_id IN ("
                "SELECT id FROM taskset_version WHERE project_id = ? AND taskset_name = ?)",
                (new_name, project_id, project_id, new_name),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()
        return counts

    def _taskset_version_row(self, row: sqlite3.Row, *, include_content: bool) -> dict[str, Any]:
        data = dict(row)
        if not include_content:
            data.pop("content", None)
        data["version"] = int(data.get("version") or 0)
        data["task_count"] = int(data.get("task_count") or 0)
        return data

    def _run_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["summary"] = json.loads(data.pop("summary_json") or "{}")
        raw_gate = data.pop("gate_json", "") or "{}"
        try:
            data["gate"] = json.loads(raw_gate)
        except (TypeError, ValueError):
            data["gate"] = {}
        raw_snapshot = data.pop("gate_config_json", "") or ""
        if raw_snapshot:
            try:
                data["gate_config"] = json.loads(raw_snapshot)
            except (TypeError, ValueError):
                data["gate_config"] = None
        else:
            data["gate_config"] = None
        try:
            data["budget"] = json.loads(data.pop("budget_json", "") or "{}")
        except (TypeError, ValueError):
            data["budget"] = {}
        return data

    def add_event(self, run_id: str, event_type: str, payload: dict[str, Any]) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS seq FROM event WHERE run_id = ?", (run_id,)).fetchone()
            seq = int(row["seq"])
            conn.execute(
                "INSERT INTO event (run_id, seq, type, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (run_id, seq, event_type, json.dumps(payload, ensure_ascii=False), _now()),
            )
        return seq

    def list_events(self, run_id: str, *, after: int = 0) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM event WHERE run_id = ? AND seq > ? ORDER BY seq",
                (run_id, int(after)),
            ).fetchall()
        return [
            {"seq": row["seq"], "type": row["type"], "payload": json.loads(row["payload_json"]), "created_at": row["created_at"]}
            for row in rows
        ]


    # -- candidates -----------------------------------------------------

    def upsert_candidates(self, *, run_id: str, project_id: str, candidates: list[dict[str, Any]]) -> None:
        now = _now()
        with self._connect() as conn:
            for item in candidates:
                candidate_id = str(item.get("id") or "")
                if not candidate_id:
                    continue
                conn.execute(
                    """
                    INSERT INTO candidate (id, run_id, project_id, fingerprint, title, category, payload_json, status, verify_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed', '{}', ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                      title = excluded.title,
                      category = excluded.category,
                      payload_json = excluded.payload_json,
                      updated_at = excluded.updated_at
                    """,
                    (
                        candidate_id,
                        run_id,
                        project_id,
                        candidate_id.removeprefix("cand_"),
                        str(item.get("title") or ""),
                        str(item.get("category") or ""),
                        json.dumps(item, ensure_ascii=False),
                        now,
                        now,
                    ),
                )

    def list_candidates(
        self,
        *,
        project_id: str | None = None,
        run_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (("project_id", project_id), ("run_id", run_id), ("status", status)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM candidate{where} ORDER BY created_at DESC, id", params).fetchall()
        return [self._candidate_row(row) for row in rows]

    def get_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM candidate WHERE id = ?", (candidate_id,)).fetchone()
        return self._candidate_row(row) if row else None

    def _candidate_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = json.loads(row["payload_json"] or "{}")
        data.update(
            {
                "id": row["id"],
                "run_id": row["run_id"],
                "project_id": row["project_id"],
                "status": row["status"],
                "verification": json.loads(row["verify_json"] or "{}"),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )
        return data

    def set_candidate_status(self, candidate_id: str, status: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE candidate SET status = ?, updated_at = ? WHERE id = ?",
                (status, _now(), candidate_id),
            )
        return self.get_candidate(candidate_id)

    def set_candidate_verification(self, candidate_id: str, result: dict[str, Any]) -> dict[str, Any] | None:
        verification_status = str(result.get("status") or "")
        status = verification_status if verification_status in {"verified", "rejected"} else None
        with self._connect() as conn:
            if status is None:
                conn.execute(
                    "UPDATE candidate SET verify_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(result, ensure_ascii=False), _now(), candidate_id),
                )
            else:
                # Never let a late verification overwrite a write-back state.
                conn.execute(
                    "UPDATE candidate SET verify_json = ?, "
                    "status = CASE WHEN status IN ('applying', 'applied') THEN status ELSE ? END, "
                    "updated_at = ? WHERE id = ?",
                    (json.dumps(result, ensure_ascii=False), status, _now(), candidate_id),
                )
        return self.get_candidate(candidate_id)

    def update_candidate_payload(self, candidate_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE candidate SET title = ?, category = ?, payload_json = ?, updated_at = ? WHERE id = ?",
                (
                    str(payload.get("title") or ""),
                    str(payload.get("category") or ""),
                    json.dumps(payload, ensure_ascii=False),
                    _now(),
                    candidate_id,
                ),
            )
        return self.get_candidate(candidate_id)

    def claim_candidate_apply(self, candidate_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE candidate SET status = 'applying', updated_at = ? WHERE id = ? AND status = 'verified'",
                (_now(), candidate_id),
            )
            if cur.rowcount != 1:
                return None
        return self.get_candidate(candidate_id)

    def finish_candidate_apply(self, candidate_id: str, status: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE candidate SET status = ?, updated_at = ? WHERE id = ?",
                (status, _now(), candidate_id),
            )
        return self.get_candidate(candidate_id)

    # -- changes (guarded write-back history) ---------------------------

    def create_change(
        self,
        *,
        change_id: str,
        project_id: str,
        candidate_id: str,
        run_id: str = "",
        candidate_title: str = "",
        target_name: str = "",
        target_lifecycle: str = "",
        status: str = "applying",
        files: list[dict[str, Any]] | None = None,
        snapshot_dir: str = "",
        warning: str = "",
        verify: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO change (
                  id, project_id, run_id, candidate_id, candidate_title, target_name, target_lifecycle,
                  status, files_json, snapshot_dir, verify_json, warning, error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                """,
                (
                    change_id,
                    project_id,
                    run_id,
                    candidate_id,
                    candidate_title,
                    target_name,
                    target_lifecycle,
                    status,
                    json.dumps(files or [], ensure_ascii=False),
                    snapshot_dir,
                    json.dumps(verify or {"status": "pending"}, ensure_ascii=False),
                    warning,
                    now,
                    now,
                ),
            )
        return self.get_change(change_id) or {}

    def get_change(self, change_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM change WHERE id = ?", (change_id,)).fetchone()
        return self._change_row(row) if row is not None else None

    def list_changes(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM change{where} ORDER BY created_at DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._change_row(row) for row in rows]

    def update_change(self, change_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "status",
            "files_json",
            "snapshot_dir",
            "verify_json",
            "warning",
            "error",
            "applied_at",
            "rolled_back_at",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        updates["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE change SET {assignments} WHERE id = ?",
                (*updates.values(), change_id),
            )
        return self.get_change(change_id)

    def set_change_verification(self, change_id: str, result: dict[str, Any]) -> dict[str, Any] | None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE change SET verify_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(result, ensure_ascii=False), _now(), change_id),
            )
        return self.get_change(change_id)

    def _change_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["files"] = json.loads(data.pop("files_json") or "[]")
        data["eval"] = json.loads(data.pop("verify_json") or "{}")
        return data

    # -- experience (lightweight retrieval) -----------------------------

    def add_experience(
        self,
        *,
        project_id: str,
        candidate: dict[str, Any],
        verification: dict[str, Any] | None = None,
        source_run_id: str | None = None,
        source_candidate_id: str | None = None,
        source_change_id: str | None = None,
    ) -> dict[str, Any]:
        fingerprint = str(candidate.get("id") or candidate.get("fingerprint") or "")
        category = str(candidate.get("category") or "")
        lesson = str(candidate.get("guidance") or candidate.get("rationale") or "")
        if str(candidate.get("guidance_style") or "abstract") == "literal" or not lesson.strip():
            # Experience must stay abstract so it cannot teach the target the exam.
            lesson = _ABSTRACT_LESSON_FALLBACKS.get(category, lesson or str(candidate.get("rationale") or ""))
        evidence = candidate.get("evidence") or []
        if verification:
            groups = verification.get("groups") if isinstance(verification.get("groups"), dict) else {}
            holdout = groups.get("holdout") if isinstance(groups.get("holdout"), dict) else {}
            evidence = list(evidence) + [
                {
                    "verification": verification.get("verdict") or verification.get("status", ""),
                    "holdout_delta": holdout.get("delta"),
                }
            ]
        tags = [str(tag) for tag in candidate.get("tags") or [] if str(tag).strip()]
        axis_tag = _EXPERIENCE_AXIS_TAGS.get(category)
        if axis_tag and axis_tag not in tags:
            tags.append(axis_tag)
        confidence = _confidence(candidate.get("confidence"))
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO experience (
                  project_id, fingerprint, category, title, lesson, evidence_json, created_at,
                  kind, tags_json, confidence, source_run_id, source_candidate_id, source_change_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, fingerprint) DO UPDATE SET
                  title = excluded.title,
                  lesson = excluded.lesson,
                  evidence_json = excluded.evidence_json,
                  updated_at = excluded.updated_at
                """,
                (
                    project_id,
                    fingerprint,
                    str(candidate.get("category") or ""),
                    str(candidate.get("title") or ""),
                    lesson,
                    json.dumps(evidence, ensure_ascii=False),
                    now,
                    str(candidate.get("kind") or "lesson"),
                    json.dumps(tags, ensure_ascii=False),
                    confidence,
                    source_run_id or candidate.get("run_id"),
                    source_candidate_id or candidate.get("id"),
                    source_change_id,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM experience WHERE project_id = ? AND fingerprint = ?",
                (project_id, fingerprint),
            ).fetchone()
        return self._experience_row(row)

    def create_experience(
        self,
        *,
        project_id: str,
        title: str,
        lesson: str,
        category: str = "prompt",
        kind: str = "lesson",
        status: str = "active",
        tags: list[str] | None = None,
        confidence: float = 0.6,
        applicability: str = "",
        scope: str = "project",
    ) -> dict[str, Any]:
        now = _now()
        tags = [str(tag) for tag in tags or [] if str(tag).strip()]
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO experience (
                  project_id, fingerprint, category, title, lesson, evidence_json, created_at,
                  scope, kind, status, tags_json, confidence, applicability, updated_at
                )
                VALUES (?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    f"manual_{uuid.uuid4().hex[:12]}",
                    category or "prompt",
                    title,
                    lesson,
                    now,
                    scope or "project",
                    kind or "lesson",
                    status or "active",
                    json.dumps(tags, ensure_ascii=False),
                    _confidence(confidence),
                    applicability or "",
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM experience WHERE id = ?", (cursor.lastrowid,)).fetchone()
        item = self._experience_row(row)
        if item is not None:
            self.record_experience_version(int(item["id"]), snapshot=experience_snapshot(item), source="create")
        return item

    def get_experience(self, experience_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM experience WHERE id = ?", (int(experience_id),)).fetchone()
        return self._experience_row(row) if row is not None else None

    def update_experience(self, experience_id: int, *, source: str = "update", **fields: Any) -> dict[str, Any] | None:
        updates = {key: value for key, value in fields.items() if key in _EXPERIENCE_EDITABLE and value is not None}
        if not updates:
            return self.get_experience(experience_id)
        if "tags" in updates:
            tags = [str(tag) for tag in updates.pop("tags") or [] if str(tag).strip()]
            updates["tags_json"] = json.dumps(tags, ensure_ascii=False)
        if "confidence" in updates:
            updates["confidence"] = _confidence(updates["confidence"])
        updates["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE experience SET {assignments} WHERE id = ?",
                (*updates.values(), int(experience_id)),
            )
            row = conn.execute("SELECT * FROM experience WHERE id = ?", (int(experience_id),)).fetchone()
        item = self._experience_row(row)
        if item is not None:
            # Bulk edits (e.g. merge) pass their own provenance; identical content
            # is deduplicated inside record_experience_version.
            self.record_experience_version(experience_id, snapshot=experience_snapshot(item), source=source)
        return item

    # -- experience version history ---------------------------------------

    def _experience_version_row(self, row: sqlite3.Row, *, include_content: bool) -> dict[str, Any]:
        data = dict(row)
        if not include_content:
            data.pop("content_json", None)
        else:
            data["content"] = json.loads(data.pop("content_json", "{}") or "{}")
        data["version"] = int(data.get("version") or 0)
        return data

    def record_experience_version(
        self,
        experience_id: int,
        *,
        snapshot: dict[str, Any],
        source: str = "update",
        created_at: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Append an immutable snapshot, returning (row, created).

        Identical content to the latest snapshot deduplicates and returns the
        latest row with ``created=False`` so no-op edits never bump the history.
        """
        hash_value = experience_content_hash(snapshot)
        conn = self._connect()
        try:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            latest = conn.execute(
                "SELECT * FROM experience_version WHERE experience_id = ? ORDER BY version DESC LIMIT 1",
                (int(experience_id),),
            ).fetchone()
            if latest is not None and latest["content_hash"] == hash_value:
                conn.execute("COMMIT")
                return self._experience_version_row(latest, include_content=True), False
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 AS next FROM experience_version WHERE experience_id = ?",
                (int(experience_id),),
            ).fetchone()
            version_id = f"xv_{uuid.uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO experience_version "
                "(id, experience_id, version, content_json, content_hash, source, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    version_id,
                    int(experience_id),
                    int(row["next"]),
                    json.dumps(snapshot, ensure_ascii=False),
                    hash_value,
                    source,
                    created_at or _now(),
                ),
            )
            inserted = conn.execute("SELECT * FROM experience_version WHERE id = ?", (version_id,)).fetchone()
            conn.execute("COMMIT")
            return self._experience_version_row(inserted, include_content=True), True
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def list_experience_versions(self, experience_id: int, *, include_content: bool = False) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM experience_version WHERE experience_id = ? ORDER BY version DESC",
                (int(experience_id),),
            ).fetchall()
        return [self._experience_version_row(row, include_content=include_content) for row in rows]

    def get_experience_version(self, version_id: str, *, include_content: bool = True) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM experience_version WHERE id = ?", (version_id,)).fetchone()
        return self._experience_version_row(row, include_content=include_content) if row is not None else None

    def delete_experience(self, experience_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM experience WHERE id = ?", (int(experience_id),))
        return cursor.rowcount > 0

    def merge_experience(self, source_id: int, target_id: int) -> dict[str, Any]:
        source = self.get_experience(source_id)
        target = self.get_experience(target_id)
        if source is None:
            raise KeyError(f"experience not found: {source_id}")
        if target is None:
            raise KeyError(f"experience not found: {target_id}")
        if source["project_id"] != target["project_id"]:
            raise ValueError("cannot merge experience across projects")
        if source_id == target_id:
            raise ValueError("cannot merge an experience into itself")
        lesson = str(target["lesson"])
        if source["lesson"] and source["lesson"] not in lesson:
            lesson = f"{lesson}\n{source['lesson']}".strip()
        tags = list(dict.fromkeys([*target.get("tags", []), *source.get("tags", [])]))
        evidence = list(target.get("evidence", [])) + [
            {"merged_from": source_id, "title": source["title"]}
        ]
        updated = self.update_experience(
            target_id,
            source="merge",
            lesson=lesson,
            tags=tags,
            confidence=max(_confidence(target.get("confidence")), _confidence(source.get("confidence"))),
        )
        with self._connect() as conn:
            conn.execute(
                "UPDATE experience SET evidence_json = ? WHERE id = ?",
                (json.dumps(evidence, ensure_ascii=False), int(target_id)),
            )
        self.delete_experience(source_id)
        return self.get_experience(target_id) or updated or target

    def list_experience(
        self,
        project_id: str | None = None,
        *,
        status: str | None = None,
        kind: str | None = None,
        tag: str | None = None,
        scope: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM experience"
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            if scope == "global":
                clauses.append("scope = 'global'")
            elif scope == "project":
                clauses.append("project_id = ?")
                params.append(project_id)
            else:
                clauses.append("(project_id = ? OR scope = 'global')")
                params.append(project_id)
        elif scope and scope != "all":
            clauses.append("scope = ?")
            params.append(scope)
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if kind and kind != "all":
            clauses.append("kind = ?")
            params.append(kind)
        if tag:
            clauses.append("tags_json LIKE ?")
            params.append(f"%{json.dumps(tag, ensure_ascii=False)}%")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC, created_at DESC LIMIT ?"
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._experience_row(row) for row in rows]

    def search_experience(
        self,
        project_id: str | None,
        query: str,
        *,
        limit: int = 5,
        status: str | None = "active",
        scope: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = self.list_experience(project_id, status=status, scope=scope, limit=500)
        wanted = _tokens(query)
        if not wanted:
            return rows[:limit]
        ranked: list[tuple[float, float, dict[str, Any]]] = []
        for row in rows:
            have = _tokens(
                f"{row['title']} {row['lesson']} {row['category']} {row['kind']} "
                f"{' '.join(row.get('tags', []))} {row.get('applicability', '')}"
            )
            relevance = len(wanted & have) / max(1, len(wanted | have))
            if relevance <= 0:
                continue
            score = relevance * _experience_factors(row)
            ranked.append((score, relevance, row))
        ranked.sort(key=lambda item: item[0], reverse=True)
        return [
            {**row, "similarity": round(relevance, 3), "score": round(score, 4)}
            for score, relevance, row in ranked[:limit]
        ]

    def record_experience_usage(self, ids: list[int], *, success: bool | None = None) -> int:
        wanted = [int(item) for item in ids if item is not None]
        if not wanted:
            return 0
        placeholders = ",".join("?" for _ in wanted)
        if success is None:
            sql = f"UPDATE experience SET usage_count = usage_count + 1 WHERE id IN ({placeholders})"
            params: list[Any] = wanted
        else:
            sql = (
                f"UPDATE experience SET usage_count = usage_count + 1, "
                f"success_count = success_count + ? WHERE id IN ({placeholders})"
            )
            params = [1 if success else 0, *wanted]
        with self._connect() as conn:
            cursor = conn.execute(sql, params)
        return cursor.rowcount

    def mark_experience_stale(self, *, source_candidate_id: str, project_id: str | None = None) -> int:
        """Mark active lessons sourced from a candidate as stale after a rejected write-back."""
        rows = self.list_experience(project_id, status="active", limit=500)
        stale_ids = [
            int(row["id"])
            for row in rows
            if str(row.get("source_candidate_id") or "") == source_candidate_id
        ]
        for experience_id in stale_ids:
            self.update_experience(experience_id, source="stale", status="stale")
        return len(stale_ids)

    def _experience_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["evidence"] = json.loads(data.pop("evidence_json") or "[]")
        data["tags"] = json.loads(data.pop("tags_json", "[]") or "[]")
        data["confidence"] = _confidence(data.get("confidence"))
        data.setdefault("scope", "project")
        data.setdefault("kind", "lesson")
        data.setdefault("status", "active")
        data.setdefault("applicability", "")
        data.setdefault("usage_count", 0)
        data.setdefault("success_count", 0)
        data["updated_at"] = data.get("updated_at") or data.get("created_at")
        return data


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]", text.lower()))


def _confidence(value: Any) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.6


def _age_days(value: Any) -> float:
    try:
        moment = datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, (datetime.now(timezone.utc) - moment).total_seconds() / 86400)


def _experience_factors(row: dict[str, Any]) -> float:
    """Confidence × recency decay × effectiveness (success rate smoothed)."""
    usage = max(0, int(row.get("usage_count") or 0))
    success = max(0, int(row.get("success_count") or 0))
    effectiveness = (success + 1) / (usage + 2)
    return (0.5 + _confidence(row.get("confidence"))) * (0.5 ** (_age_days(row.get("updated_at")) / 90)) * effectiveness


__all__ = ["Store", "SCHEMA"]
