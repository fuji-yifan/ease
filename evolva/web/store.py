from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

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
  error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  started_at TEXT,
  ended_at TEXT
);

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
  UNIQUE (project_id, fingerprint)
);
"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class Store:
    """Small SQLite-backed state store for the clinic web layer."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)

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
        target_id = f"tgt_{uuid.uuid4().hex[:10]}"
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO target (id, project_id, name, type, lifecycle, config_json, status) VALUES (?, ?, ?, ?, ?, ?, 'stopped')",
                (target_id, project_id, name, type_, lifecycle, json.dumps(config, ensure_ascii=False)),
            )
            row = conn.execute("SELECT * FROM target WHERE project_id = ? AND name = ?", (project_id, name)).fetchone()
        return self._target_row(row)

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

    def create_run(self, *, project_id: str, target_id: str, taskset_path: str) -> dict[str, Any]:
        run_id = f"run_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO run (id, project_id, target_id, taskset_path, status, created_at) VALUES (?, ?, ?, ?, 'queued', ?)",
                (run_id, project_id, target_id, taskset_path, _now()),
            )
        return self.get_run(run_id) or {}

    def update_run(self, run_id: str, **fields: Any) -> None:
        allowed = {"status", "report_path", "summary_json", "error", "started_at", "ended_at"}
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

    def _run_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["summary"] = json.loads(data.pop("summary_json") or "{}")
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
    ) -> dict[str, Any]:
        fingerprint = str(candidate.get("id") or candidate.get("fingerprint") or "")
        lesson = str(candidate.get("guidance") or candidate.get("rationale") or "")
        evidence = candidate.get("evidence") or []
        if verification:
            evidence = list(evidence) + [{"verification": verification.get("status", "")}]
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO experience (project_id, fingerprint, category, title, lesson, evidence_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, fingerprint) DO UPDATE SET
                  lesson = excluded.lesson,
                  evidence_json = excluded.evidence_json
                """,
                (
                    project_id,
                    fingerprint,
                    str(candidate.get("category") or ""),
                    str(candidate.get("title") or ""),
                    lesson,
                    json.dumps(evidence, ensure_ascii=False),
                    _now(),
                ),
            )
            row = conn.execute(
                "SELECT * FROM experience WHERE project_id = ? AND fingerprint = ?",
                (project_id, fingerprint),
            ).fetchone()
        return self._experience_row(row)

    def list_experience(self, project_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM experience WHERE project_id = ? ORDER BY created_at DESC LIMIT ?",
                (project_id, int(limit)),
            ).fetchall()
        return [self._experience_row(row) for row in rows]

    def search_experience(self, project_id: str, query: str, *, limit: int = 5) -> list[dict[str, Any]]:
        rows = self.list_experience(project_id, limit=200)
        wanted = _tokens(query)
        if not wanted:
            return rows[:limit]
        ranked: list[tuple[float, dict[str, Any]]] = []
        for row in rows:
            have = _tokens(f"{row['title']} {row['lesson']} {row['category']}")
            overlap = len(wanted & have) / max(1, len(wanted | have))
            if overlap > 0:
                ranked.append((overlap, row))
        ranked.sort(key=lambda item: item[0], reverse=True)
        return [{**row, "similarity": round(score, 3)} for score, row in ranked[:limit]]

    def _experience_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["evidence"] = json.loads(data.pop("evidence_json") or "[]")
        return data


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]", text.lower()))


__all__ = ["Store", "SCHEMA"]
