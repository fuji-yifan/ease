from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from evolva.config import AgentConfig
from evolva.eval.harness import EvalHarness
from evolva.project.advisor import write_suggestions
from evolva.project.manifest import ProjectSpec
from evolva.web.store import Store


def load_tasks(path: str | Path) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    with Path(path).expanduser().open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            tasks.append(json.loads(line))
    return tasks


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class RunWorker:
    """Execute clinic runs off the request thread and stream progress as events."""

    def __init__(self, store: Store, clinic_home: str | Path):
        self.store = store
        self.clinic_home = Path(clinic_home).expanduser().resolve()
        self._threads: dict[str, threading.Thread] = {}
        self._cancelled: set[str] = set()
        self._lock = threading.Lock()

    def start(self, run_id: str) -> None:
        thread = threading.Thread(target=self._execute, args=(run_id,), daemon=True, name=f"ease-{run_id}")
        with self._lock:
            self._threads[run_id] = thread
        thread.start()

    def cancel(self, run_id: str) -> None:
        with self._lock:
            self._cancelled.add(run_id)

    def is_cancelled(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._cancelled

    def _emit(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        self.store.add_event(run_id, event_type, payload)

    def _execute(self, run_id: str) -> None:
        run = self.store.get_run(run_id)
        if run is None:
            return
        project = self.store.get_project(run["project_id"])
        target_row = self.store.get_target(run["target_id"])
        if project is None or target_row is None:
            self._fail(run_id, "project or target is missing")
            return
        self.store.update_run(run_id, status="preparing", started_at=_now())
        self._emit(run_id, "run_started", {"run_id": run_id, "project_id": project["id"], "target": target_row["name"]})
        adapter = None
        try:
            spec = ProjectSpec.from_file(project["manifest_path"])
            adapter = spec.build_target(target_row["name"])
            report_dir = self.clinic_home / "projects" / project["id"] / "reports"
            harness = EvalHarness(AgentConfig(root=spec.root, eval_results_dir=report_dir), target=adapter)
            tasks = load_tasks(run["taskset_path"])
            self.store.update_run(run_id, status="running")
            results = []
            for task in tasks:
                if self.is_cancelled(run_id):
                    self.store.update_run(run_id, status="cancelled", ended_at=_now())
                    self._emit(run_id, "run_cancelled", {"run_id": run_id})
                    return
                task_id = str(task.get("id", "unnamed"))
                self._emit(run_id, "task_started", {"task_id": task_id})
                result = harness.run_task(task)
                results.append(result)
                self._emit(
                    run_id,
                    "task_done",
                    {
                        "task_id": result.id,
                        "status": "skipped" if result.skipped else ("passed" if result.passed else "failed"),
                        "score": result.score,
                        "duration_ms": result.duration_ms,
                        "skip_reason": result.skip_reason,
                    },
                )
            payload = harness.report_payload(results, name=Path(run["taskset_path"]).stem)
            payload["target_name"] = target_row["name"]
            report_dir.mkdir(parents=True, exist_ok=True)
            report_path = report_dir / f"{run_id}.json"
            report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            suggestions = write_suggestions(report_path, payload, spec=spec, tasks=tasks)
            self.store.upsert_candidates(run_id=run_id, project_id=project["id"], candidates=suggestions)
            self._emit(run_id, "suggestions_ready", {"run_id": run_id, "count": len(suggestions)})
            self.store.update_run(
                run_id,
                status="finished",
                report_path=str(report_path),
                summary_json=json.dumps(payload["summary"], ensure_ascii=False),
                ended_at=_now(),
            )
            self._emit(run_id, "run_finished", {"run_id": run_id, "summary": payload["summary"]})
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI as a run error
            self._fail(run_id, str(exc))
        finally:
            if adapter is not None:
                adapter.close()

    def _fail(self, run_id: str, message: str) -> None:
        self.store.update_run(run_id, status="error", error=message, ended_at=_now())
        self._emit(run_id, "error", {"run_id": run_id, "message": message})
