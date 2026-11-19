from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from evolva.config import AgentConfig
from evolva.eval.goals import GateConfig, load_gate
from evolva.eval.harness import EvalHarness
from evolva.project.advisor import write_suggestions
from evolva.project.attribution import attribute_report, attribute_task
from evolva.project.taskset_gen import parse_jsonl_text
from evolva.web.store import Store
from evolva.web.targets import spec_with_store_targets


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
        adapter = None
        try:
            content, taskset_name = self._content_for_run(run)
            if content is None:
                tasks = load_tasks(run["taskset_path"])
            else:
                tasks, errors = parse_jsonl_text(content)
                if errors:
                    raise ValueError(f"taskset line {errors[0]['line']}: {errors[0]['error']}")
            gate_config, gate_error = self._gate_for_run(run, Path(run["taskset_path"]))
            display_name = Path(taskset_name).stem
            # total is emitted up front so the UI can show "done / total"
            # progress from the first event instead of waiting for the report.
            self._emit(
                run_id,
                "run_started",
                {
                    "run_id": run_id,
                    "project_id": project["id"],
                    "target": target_row["name"],
                    "total": len(tasks),
                },
            )
            spec = spec_with_store_targets(self.store, project)
            adapter = spec.build_target(target_row["name"])
            report_dir = self.clinic_home / "projects" / project["id"] / "reports"
            harness = EvalHarness(AgentConfig(root=spec.root, eval_results_dir=report_dir), target=adapter)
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
                failed_checks = [
                    str(check.get("name", ""))
                    for check in (result.score_report or {}).get("checks", [])
                    if not check.get("passed") and not check.get("skipped")
                ]
                verdict = attribute_task(task, result)
                self._emit(
                    run_id,
                    "task_done",
                    {
                        "task_id": result.id,
                        "status": "skipped" if result.skipped else ("passed" if result.passed else "failed"),
                        "score": result.score,
                        "duration_ms": result.duration_ms,
                        "skip_reason": result.skip_reason,
                        "failed_checks": failed_checks,
                        "attribution": verdict["category"],
                        "vetoed": bool((result.score_report or {}).get("vetoes")),
                    },
                )
            payload = harness.report_payload(results, name=display_name)
            payload["target_name"] = target_row["name"]
            payload["taskset"] = {
                "name": taskset_name,
                "version_id": run.get("taskset_version_id") or "",
                "version": int(run.get("taskset_version") or 0),
                "content_hash": run.get("taskset_hash") or "",
            }
            attribution = attribute_report(payload, tasks)
            payload["attribution"] = attribution
            for task_id, entry in attribution["tasks"].items():
                if task_id in payload["tasks"]:
                    payload["tasks"][task_id]["attribution"] = entry
            gate_payload = self._compute_gate(
                harness, run, results, gate_config, gate_error, name=display_name
            )
            if gate_payload is not None:
                payload["gate"] = gate_payload
                self._emit(
                    run_id,
                    "gate_ready",
                    {
                        "run_id": run_id,
                        "ok": bool(gate_payload.get("ok")),
                        "pass_rate": gate_payload.get("pass_rate", 0.0),
                        "regressions": len(gate_payload.get("regressions") or []),
                    },
                )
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
                gate_json=json.dumps(gate_payload or {}, ensure_ascii=False),
                ended_at=_now(),
            )
            self._emit(
                run_id,
                "run_finished",
                {"run_id": run_id, "summary": payload["summary"], "gate": gate_payload or {}},
            )
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI as a run error
            message = str(exc)
            hint = str(getattr(exc, "hint", "") or "")
            if hint and hint not in message:
                message = f"{message} — {hint}"
            self._fail(run_id, message)
        finally:
            if adapter is not None:
                adapter.close()

    def _content_for_run(self, run: dict[str, Any]) -> tuple[str | None, str]:
        version_id = run.get("taskset_version_id") or ""
        if not version_id:
            return None, run.get("taskset_name") or Path(run["taskset_path"]).name
        version = self.store.get_taskset_version(version_id)
        if version is None:
            raise ValueError(f"taskset version snapshot missing: {version_id}")
        return version["content"], version["taskset_name"]

    def _gate_for_run(self, run: dict[str, Any], path: Path) -> tuple[GateConfig | None, str]:
        if not run.get("taskset_version_id"):
            return load_gate(path)
        snapshot = run.get("gate_config")
        if not snapshot:
            return None, ""
        error = str(snapshot.get("error") or "")
        if error:
            return None, error
        raw = snapshot.get("gate")
        if not raw:
            return None, ""
        config = GateConfig.from_dict(raw)
        if config.errors:
            return None, "invalid gate: " + "; ".join(config.errors)
        return config, ""

    def _compute_gate(
        self,
        harness: EvalHarness,
        run: dict[str, Any],
        results: list[Any],
        gate_config: Any,
        gate_error: str,
        *,
        name: str,
    ) -> dict[str, Any] | None:
        if gate_error:
            return {
                "ok": False,
                "pass_rate": 0.0,
                "messages": [],
                "regressions": [gate_error],
                "thresholds": {},
                "tags": [],
                "tag_mode": "any",
                "baseline": "",
            }
        if gate_config is None:
            return None
        baseline = self._resolve_baseline(run, gate_config)
        gate = harness.gate(
            results,
            baseline_path=baseline,
            min_score=gate_config.min_score,
            no_regression=gate_config.no_regression,
            max_p95_ms=gate_config.max_p95_ms,
            max_cost_usd=gate_config.max_cost_usd,
            name=name,
            min_pass_rate=gate_config.min_pass_rate,
            strict=gate_config.strict,
            tags=gate_config.tags,
            tag_mode=gate_config.tag_mode,
            risk_veto=gate_config.risk_veto,
        )
        return gate.to_dict()

    def _resolve_baseline(self, run: dict[str, Any], gate_config: Any) -> Path | None:
        if not gate_config.no_regression:
            return None
        taskset = Path(run["taskset_path"]).expanduser().resolve()
        if gate_config.baseline:
            candidate = Path(gate_config.baseline).expanduser()
            if not candidate.is_absolute():
                candidate = taskset.parent / candidate
            return candidate
        wanted_name = run.get("taskset_name") or taskset.name
        for other in self.store.list_runs(project_id=run["project_id"]):
            if other["id"] == run["id"] or other["status"] != "finished":
                continue
            if not other.get("report_path"):
                continue
            same = bool(other.get("taskset_name")) and other["taskset_name"] == wanted_name
            if not same:
                try:
                    same = Path(other["taskset_path"]).expanduser().resolve() == taskset
                except OSError:
                    same = False
            if same:
                return Path(other["report_path"]).expanduser()
        return None

    def _fail(self, run_id: str, message: str) -> None:
        self.store.update_run(run_id, status="error", error=message, ended_at=_now())
        self._emit(run_id, "error", {"run_id": run_id, "message": message})
