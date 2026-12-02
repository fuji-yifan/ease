from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from evolva.project.verifier import evaluate_after_apply
from evolva.project.writer import rollback_snapshot
from evolva.web.store import Store
from evolva.web.targets import spec_with_store_targets
from evolva.web.worker import load_tasks


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class ChangeEvalWorker:
    """Rerun affected tasks after a candidate is written back to source."""

    def __init__(self, store: Store, clinic_home: str | Path):
        self.store = store
        self.clinic_home = Path(clinic_home).expanduser().resolve()
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()

    def start(self, change_id: str) -> None:
        with self._lock:
            existing = self._threads.get(change_id)
            if existing is not None and existing.is_alive():
                return
            thread = threading.Thread(
                target=self._execute,
                args=(change_id,),
                daemon=True,
                name=f"ease-change-{change_id}",
            )
            self._threads[change_id] = thread
        thread.start()

    def recover(self) -> None:
        for change in self.store.list_changes(status="applying"):
            self._recover_applying(change)
        for change in self.store.list_changes(status="applied"):
            status = str((change.get("eval") or {}).get("status") or "")
            external = str(change.get("target_lifecycle") or "") == "external"
            if external:
                # External processes must be rebuilt/restarted by the user; a
                # rerun against the old process would report misleading scores.
                if status in {"pending", "running"}:
                    self.store.set_change_verification(
                        str(change["id"]),
                        {
                            "status": "pending_reload",
                            "mode": "write_back",
                            "detail": "外部目标不会自动重启；请重新构建/重启后点击「重新评测」。",
                        },
                    )
                continue
            if status in {"pending", "running"}:
                self.start(str(change["id"]))

    def _recover_applying(self, change: dict[str, Any]) -> None:
        change_id = str(change["id"])
        message = "服务在写回过程中重启"
        try:
            project = self.store.get_project(str(change["project_id"]))
            if project is None:
                raise ValueError("项目不存在")
            spec = spec_with_store_targets(self.store, project)
            result = rollback_snapshot(
                spec,
                change,
                snapshot_dir=str(change.get("snapshot_dir") or ""),
                force=False,
            )
            if result.ok:
                self.store.finish_candidate_apply(str(change["candidate_id"]), "verified")
                self.store.update_change(
                    change_id,
                    status="failed",
                    error=f"{message}；已自动恢复到写回前状态",
                )
            else:
                self.store.update_change(
                    change_id,
                    status="failed",
                    error=f"{message}；无法安全自动恢复，请人工检查快照（{change.get('snapshot_dir')}）",
                )
        except Exception as exc:  # noqa: BLE001 - recovery must never crash startup
            self.store.update_change(change_id, status="failed", error=f"{message}：{exc}")

    def _execute(self, change_id: str) -> None:
        change = self.store.get_change(change_id)
        if change is None or change.get("status") != "applied":
            return
        self.store.set_change_verification(
            change_id,
            {"status": "running", "mode": "write_back", "started_at": _now()},
        )
        try:
            candidate = self.store.get_candidate(str(change["candidate_id"]))
            run = self.store.get_run(str(change["run_id"]))
            project = self.store.get_project(str(change["project_id"]))
            if candidate is None or run is None or project is None:
                raise ValueError("变更关联的候选、运行或项目已不存在")
            if not run["report_path"]:
                raise ValueError("运行还没有报告")
            spec = spec_with_store_targets(self.store, project)
            tasks = load_tasks(run["taskset_path"])
            report = json.loads(Path(run["report_path"]).read_text(encoding="utf-8"))
            target_name = str(report.get("target_name") or change.get("target_name") or "")
            if not target_name:
                target_row = self.store.get_target(str(run["target_id"]))
                target_name = str(target_row["name"]) if target_row else ""
            result = evaluate_after_apply(
                candidate,
                report,
                spec,
                tasks,
                target_name=target_name,
                max_tasks=10,
            )
        except Exception as exc:  # noqa: BLE001 - persisted to the UI as eval error
            self.store.set_change_verification(
                change_id,
                {"status": "error", "mode": "write_back", "detail": str(exc), "finished_at": _now()},
            )
            return

        latest = self.store.get_change(change_id)
        if latest is None:
            return
        if latest.get("status") != "applied":
            self.store.set_change_verification(
                change_id,
                {**result, "status": "cancelled", "detail": "回滚发生后才完成评测", "finished_at": _now()},
            )
            return

        result = {**result, "finished_at": _now()}
        self.store.set_change_verification(change_id, result)
        if str(result.get("verdict") or "") == "rejected":
            self.store.mark_experience_stale(
                source_candidate_id=str(change["candidate_id"]),
                project_id=str(change["project_id"]),
            )
        self.store.add_event(
            str(change["run_id"]),
            "change_evaluated",
            {
                "change_id": change_id,
                "candidate_id": change["candidate_id"],
                "status": result.get("status"),
                "ok": bool(result.get("ok")),
                "before_avg": result.get("before_avg"),
                "after_avg": result.get("after_avg"),
                "delta": result.get("delta"),
            },
        )
