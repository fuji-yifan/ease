from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from evolva.compat import resolve_db_path, resolve_home
from evolva.eval.goals import GateConfig, clear_gate, load_gate, meta_path, write_gate
from evolva.project.discover import (
    default_manifest_path,
    discover_project,
    resolve_input_path,
    write_manifest,
)
from evolva.project.attribution import attribute_report
from evolva.project.manifest import ProjectSpec
from evolva.project.safety import PathGuard, UnsafePathError
from evolva.project.scanner import scan_anchor_report, scan_surfaces
from evolva.project.taskset_gen import (
    LLMGenerationError,
    default_taskset_path,
    generate_tasks,
    parse_jsonl_text,
    write_taskset,
)
from evolva.project.writer import WriteBackError
from evolva.web.change_worker import ChangeEvalWorker
from evolva.web.service import (
    apply_candidate_by_id,
    experience_ablation,
    export_candidate_by_id,
    get_change_detail,
    list_project_changes,
    reevaluate_change_by_id,
    rollback_change_by_id,
    suggestions_for_run,
    verify_candidate_by_id,
)
from evolva.web.store import RunBusyError, Store
from evolva.web.targets import (
    TargetSupervisor,
    TargetValidationError,
    lifecycle_for,
    preflight_target,
    validate_target,
)
from evolva.web.experience_versions import content_hash as experience_content_hash
from evolva.web.experience_versions import experience_snapshot
from evolva.web.experience_versions import render_diff as render_experience_diff
from evolva.web.experience_versions import source_label as experience_source_label
from evolva.web.versions import diff_tasks, read_taskset, record_version
from evolva.web.worker import RunWorker, load_tasks

_TERMINAL = {"finished", "error", "cancelled"}


class ProjectIn(BaseModel):
    path: str


class RunBudget(BaseModel):
    max_tasks: int | None = Field(default=None, ge=0)
    max_duration_s: float | None = Field(default=None, ge=0)
    max_total_tokens: int | None = Field(default=None, ge=0)
    max_cost_usd: float | None = Field(default=None, ge=0)


class RunIn(BaseModel):
    project_id: str
    target: str
    taskset: str = ""
    taskset_version_id: str = ""
    budget: RunBudget | None = None
    trials: int = Field(default=1, ge=1, le=3)


class ScanIn(BaseModel):
    max_anchors: int | None = Field(default=None, ge=1)


class CandidatePatch(BaseModel):
    status: str


class ApplyIn(BaseModel):
    confirm: bool = False


class RollbackIn(BaseModel):
    confirm: bool = False
    force: bool = False


class TasksetGenerateIn(BaseModel):
    mode: str = "rules"
    limit: int = 12


class TasksetSaveIn(BaseModel):
    name: str
    content: str
    overwrite: bool = False


class TasksetRenameIn(BaseModel):
    new_name: str


class GateIn(BaseModel):
    strict: bool | None = None
    min_pass_rate: float | None = None
    min_score: float | None = None
    max_p95_ms: int | None = None
    max_cost_usd: float | None = None
    no_regression: bool = False
    baseline: str = ""
    tags: list[str] = Field(default_factory=list)
    tag_mode: str = "any"
    risk_veto: bool = True


class TargetIn(BaseModel):
    name: str
    type: str
    config: dict[str, Any] = Field(default_factory=dict)


class TargetPatch(BaseModel):
    name: str | None = None
    type: str | None = None
    config: dict[str, Any] | None = None


class ExperienceIn(BaseModel):
    project_id: str
    title: str
    lesson: str
    category: str = "prompt"
    kind: str = "lesson"
    status: str = "active"
    tags: list[str] = Field(default_factory=list)
    confidence: float = 0.6
    applicability: str = ""


class ExperiencePatch(BaseModel):
    title: str | None = None
    lesson: str | None = None
    category: str | None = None
    kind: str | None = None
    status: str | None = None
    tags: list[str] | None = None
    confidence: float | None = None
    applicability: str | None = None
    scope: str | None = None


class ExperienceMergeIn(BaseModel):
    target_id: int


class ExperienceRestoreIn(BaseModel):
    version_id: str


_TASKSET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.jsonl$")


def _taskset_dir(home: Path, project_id: str) -> Path:
    return home / "projects" / project_id / "tasksets"


def _validate_taskset_name(raw: str) -> str:
    name = raw.strip()
    if not _TASKSET_NAME.match(name) or ".." in name:
        raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": f"invalid taskset name: {raw}"})
    return name


def _taskset_path(home: Path, project_id: str, raw_name: str) -> tuple[Path, Path]:
    root = _taskset_dir(home, project_id)
    name = _validate_taskset_name(raw_name)
    target = root / name
    if target.is_symlink():
        raise HTTPException(403, detail={"code": "WRITE_DENIED", "message": f"taskset is a symlink: {name}"})
    return root, target


def _path_key(raw: str) -> str:
    return str(Path(raw).expanduser().resolve())


def _run_brief(run: dict[str, Any]) -> dict[str, Any]:
    summary = run.get("summary") or {}
    total = int(summary.get("total") or 0)
    skipped = int(summary.get("skipped") or 0)
    passed = int(summary.get("passed") or 0)
    scored = int(summary.get("scored") or (total - skipped))
    raw_rate = summary.get("pass_rate")
    pass_rate = float(raw_rate) if raw_rate is not None else (passed / scored if scored else 0.0)
    return {
        "id": run["id"],
        "status": run["status"],
        "created_at": run["created_at"],
        "ended_at": run.get("ended_at"),
        "summary": summary,
        "pass_rate": round(pass_rate, 4) if scored else None,
        "gate": run.get("gate") or {},
        "taskset_name": run.get("taskset_name") or "",
        "taskset_version_id": run.get("taskset_version_id") or "",
        "taskset_version": int(run.get("taskset_version") or 0),
        "taskset_hash": run.get("taskset_hash") or "",
    }


def _version_info(store: Store, run: dict[str, Any]) -> dict[str, Any] | None:
    version_id = run.get("taskset_version_id") or ""
    if not version_id:
        return None
    row = store.get_taskset_version(version_id, include_content=False)
    if row is None:
        return None
    return {
        "id": row["id"],
        "version": row["version"],
        "content_hash": row["content_hash"],
        "taskset_name": row["taskset_name"],
        "created_at": row["created_at"],
        "source": row["source"],
    }


def _enrich_run(store: Store, run: dict[str, Any] | None) -> dict[str, Any] | None:
    if run is None:
        return None
    info = _version_info(store, run)
    if info is not None:
        run["taskset_version_info"] = info
    return run


def _taskset_file_state(home: Path, store: Store, project_id: str, name: str) -> dict[str, Any]:
    path = _taskset_dir(home, project_id) / name
    versions = store.list_taskset_versions(
        project_id=project_id, taskset_name=name, include_content=False
    )
    file_hash = ""
    if path.is_file():
        try:
            _content, file_hash = read_taskset(path)
        except (OSError, UnicodeDecodeError):
            file_hash = ""
    current = next((item for item in versions if file_hash and item["content_hash"] == file_hash), None)
    if not path.is_file():
        state = "missing"
    elif not versions:
        state = "untracked"
    elif current is not None:
        state = "clean"
    else:
        state = "modified"
    return {
        "taskset_name": name,
        "file_path": str(path),
        "file_exists": path.is_file(),
        "file_hash": file_hash,
        "file_state": state,
        "latest_version_id": versions[0]["id"] if versions else "",
        "current_version_id": current["id"] if current is not None else "",
        "versions": versions,
    }


def _version_run_stats(store: Store, project_id: str) -> dict[str, dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}
    for run in store.list_runs(project_id=project_id):
        version_id = run.get("taskset_version_id") or ""
        if not version_id:
            continue
        entry = stats.setdefault(version_id, {"run_count": 0, "last_run": None})
        entry["run_count"] += 1
        if entry["last_run"] is None:
            entry["last_run"] = run
    return stats


def _taskset_entry(path: Path, runs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    try:
        count = len(load_tasks(path))
    except (OSError, ValueError):
        count = 0
    stat = path.stat()
    runs = runs or []
    gate, _error = load_gate(path)
    return {
        "name": path.name,
        "path": str(path),
        "count": count,
        "size_bytes": stat.st_size,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stat.st_mtime)),
        "run_count": len(runs),
        "last_run": _run_brief(runs[0]) if runs else None,
        "gate": gate.to_dict() if gate is not None else None,
    }


def create_app(*, db_path: str | Path | None = None, clinic_home: str | Path | None = None) -> FastAPI:
    if clinic_home:
        home = Path(clinic_home).expanduser().resolve()
    else:
        home = resolve_home()
    home.mkdir(parents=True, exist_ok=True)
    store = Store(resolve_db_path(home, db_path))
    worker = RunWorker(store, home)
    change_worker = ChangeEvalWorker(store, home)
    worker.recover()
    change_worker.recover()
    supervisor = TargetSupervisor(store, home)
    store.reset_target_statuses()
    app = FastAPI(title="EASE", version="0.1.0")
    app.state.store = store
    app.state.worker = worker
    app.state.change_worker = change_worker
    app.state.target_supervisor = supervisor
    app.state.clinic_home = home
    app.router.add_event_handler("shutdown", supervisor.stop_all)

    def ok(data: Any) -> dict[str, Any]:
        return {"data": data, "request_id": f"req_{uuid.uuid4().hex[:10]}"}

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, dict) else {"code": "ERROR", "message": str(exc.detail)}
        return JSONResponse({"error": detail, "request_id": f"req_{uuid.uuid4().hex[:10]}"}, status_code=exc.status_code)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return ok({"status": "ok"})

    @app.post("/api/projects/detect")
    def detect_project(body: ProjectIn) -> dict[str, Any]:
        path = resolve_input_path(body.path)
        if not path.exists():
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": f"path not found: {path}"})
        try:
            return ok(discover_project(path).to_dict())
        except (OSError, ValueError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc

    @app.post("/api/projects", status_code=201)
    def add_project(body: ProjectIn) -> dict[str, Any]:
        path = resolve_input_path(body.path)
        try:
            spec = _spec_from_path(path, home)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        return ok(_register_spec(store, spec))

    @app.get("/api/projects")
    def list_projects() -> dict[str, Any]:
        return ok(store.list_projects())

    @app.get("/api/projects/{project_id}")
    def get_project(project_id: str) -> dict[str, Any]:
        project = store.get_project(project_id)
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        return ok(project)

    @app.get("/api/projects/{project_id}/surfaces")
    def list_surfaces(project_id: str) -> dict[str, Any]:
        project = store.get_project(project_id)
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        try:
            spec = ProjectSpec.from_file(project["manifest_path"])
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        files = scan_surfaces(spec)
        return ok({"surfaces": spec.surfaces, "files": [item.to_dict() for item in files]})

    @app.get("/api/projects/{project_id}/surfaces/content")
    def get_surface_content(project_id: str, path: str) -> dict[str, Any]:
        project = store.get_project(project_id)
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        try:
            spec = ProjectSpec.from_file(project["manifest_path"])
            guard = PathGuard(spec.root, spec.safety.get("deny_paths", []))
            target = guard.resolve(path)
        except (FileNotFoundError, ValueError, UnsafePathError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        if not target.is_file():
            raise HTTPException(404, detail={"code": "SURFACE_NOT_FOUND", "message": f"surface file not found: {path}"})
        try:
            text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": f"surface is not readable text: {path}"}) from exc
        return ok({"path": guard.relative(target), "text": text[:256_000]})

    @app.post("/api/projects/{project_id}/scan")
    def scan_project(project_id: str, body: ScanIn | None = None) -> dict[str, Any]:
        project = store.get_project(project_id)
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        try:
            spec = ProjectSpec.from_file(project["manifest_path"])
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        report = scan_anchor_report(spec, max_anchors=body.max_anchors if body else None)
        return ok({"project_id": project["id"], **report})

    def target_or_404(target_id: str) -> dict[str, Any]:
        target = store.get_target(target_id)
        if target is None:
            raise HTTPException(404, detail={"code": "TARGET_NOT_FOUND", "message": f"target not found: {target_id}"})
        return target

    @app.post("/api/projects/{project_id}/targets", status_code=201)
    def create_target(project_id: str, body: TargetIn) -> dict[str, Any]:
        if store.get_project(project_id) is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        try:
            name, type_, config = validate_target(name=body.name, type_=body.type, config=body.config)
        except TargetValidationError as exc:
            raise HTTPException(400, detail={"code": exc.code, "message": str(exc)}) from exc
        row = store.upsert_target(
            project_id=project_id,
            name=name,
            type_=type_,
            lifecycle=lifecycle_for(type_),
            config=config,
        )
        return ok(row)

    @app.patch("/api/targets/{target_id}")
    def update_target(target_id: str, body: TargetPatch) -> dict[str, Any]:
        target = target_or_404(target_id)
        if supervisor.has(target_id):
            raise HTTPException(
                409,
                detail={"code": "TARGET_RUNNING", "message": "目标正在运行，请先停止再修改"},
            )
        project = store.get_project(str(target["project_id"]))
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": "project not found"})
        type_raw = body.type if body.type is not None else str(target["type"])
        name_raw = body.name if body.name is not None else str(target["name"])
        config = body.config if body.config is not None else dict(target.get("config") or {})
        try:
            name, type_, config = validate_target(name=name_raw, type_=type_raw, config=config)
        except TargetValidationError as exc:
            raise HTTPException(400, detail={"code": exc.code, "message": str(exc)}) from exc
        if any(item["name"] == name and item["id"] != target_id for item in project["targets"]):
            raise HTTPException(409, detail={"code": "TARGET_NAME_TAKEN", "message": f"target name already exists: {name}"})
        updated = store.update_target(
            target_id,
            name=name,
            type_=type_,
            lifecycle=lifecycle_for(type_),
            config=config,
        )
        return ok(updated)

    @app.delete("/api/targets/{target_id}")
    def delete_target(target_id: str) -> dict[str, Any]:
        target = target_or_404(target_id)
        if supervisor.has(target_id):
            raise HTTPException(
                409,
                detail={"code": "TARGET_RUNNING", "message": "目标正在运行，请先停止再删除"},
            )
        run_count = store.target_run_count(target_id)
        if run_count:
            raise HTTPException(
                409,
                detail={
                    "code": "TARGET_IN_USE",
                    "message": f"该目标已有 {run_count} 次评测记录，保留它以便追溯历史",
                },
            )
        store.delete_target(target_id)
        return ok({"id": target_id, "name": target["name"], "deleted": True})

    @app.post("/api/targets/{target_id}/up")
    def up_target(target_id: str) -> dict[str, Any]:
        target = target_or_404(target_id)
        project = store.get_project(str(target["project_id"]))
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": "project not found"})
        try:
            adapter = supervisor.up(project, target)
        except TargetValidationError as exc:
            status_code = 409 if exc.code == "TARGET_NOT_MANAGED" else 400
            raise HTTPException(status_code, detail={"code": exc.code, "message": str(exc)}) from exc
        updated = store.get_target(target_id) or target
        return ok({**updated, "health": {"healthy": bool(adapter.health()), "detail": "managed process"}})

    @app.post("/api/targets/{target_id}/down")
    def down_target(target_id: str) -> dict[str, Any]:
        target = target_or_404(target_id)
        if target.get("lifecycle") != "managed":
            raise HTTPException(
                409,
                detail={"code": "TARGET_NOT_MANAGED", "message": "外部目标由你自行启停"},
            )
        supervisor.down(target_id)
        return ok(store.get_target(target_id) or target)

    @app.get("/api/targets/{target_id}/health")
    def target_health(target_id: str) -> dict[str, Any]:
        target = target_or_404(target_id)
        health = supervisor.health(target)
        return ok(
            {
                "target_id": target_id,
                "status": target["status"],
                "healthy": bool(health.get("healthy")),
                "detail": str(health.get("detail") or ""),
                "url": str(health.get("url") or ""),
            }
        )

    @app.get("/api/tasksets/preview")
    def preview_taskset(path: str) -> dict[str, Any]:
        taskset = Path(path).expanduser().resolve()
        if not taskset.is_file():
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": f"taskset not found: {taskset}"})
        tasks: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        try:
            lines = taskset.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": f"taskset is not readable text: {taskset}"}) from exc
        for index, line in enumerate(lines, start=1):
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            try:
                task = json.loads(text)
            except json.JSONDecodeError as exc:
                errors.append({"line": index, "error": str(exc)})
                continue
            if not isinstance(task, dict):
                errors.append({"line": index, "error": "task must be a JSON object"})
                continue
            tasks.append(task)
        return ok({"path": str(taskset), "count": len(tasks), "tasks": tasks[:200], "errors": errors[:20]})

    @app.get("/api/projects/{project_id}/tasksets")
    def list_project_tasksets(project_id: str) -> dict[str, Any]:
        project = store.get_project(project_id)
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        root = _taskset_dir(home, project["id"])
        runs_by_path: dict[str, list[dict[str, Any]]] = {}
        for run in store.list_runs(project_id=project["id"]):
            runs_by_path.setdefault(_path_key(run["taskset_path"]), []).append(run)
        entries: list[dict[str, Any]] = []
        if root.is_dir():
            for item in root.iterdir():
                if item.is_symlink() or not item.is_file():
                    continue
                if not _TASKSET_NAME.match(item.name) or ".." in item.name:
                    continue
                entries.append(_taskset_entry(item, runs_by_path.get(_path_key(str(item)))))
        entries.sort(key=lambda entry: (entry["updated_at"], entry["name"]), reverse=True)
        return ok({"directory": str(root), "tasksets": entries})

    @app.post("/api/projects/{project_id}/tasksets/generate")
    def generate_project_taskset(project_id: str, body: TasksetGenerateIn) -> dict[str, Any]:
        project = store.get_project(project_id)
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        try:
            spec = ProjectSpec.from_file(project["manifest_path"])
            draft = generate_tasks(spec, mode=body.mode, limit=body.limit, clinic_home=home)
        except LLMGenerationError as exc:
            code = "LLM_UNAVAILABLE" if exc.unavailable else "INVALID_ARGUMENT"
            status = 503 if exc.unavailable else 400
            raise HTTPException(status, detail={"code": code, "message": str(exc)}) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        draft.suggested_path = str(
            default_taskset_path(project["id"], home, f"generated-{time.strftime('%Y%m%d-%H%M%S')}.jsonl")
        )
        return ok(draft.to_dict())

    @app.post("/api/projects/{project_id}/tasksets/save")
    def save_project_taskset(project_id: str, body: TasksetSaveIn) -> dict[str, Any]:
        project = store.get_project(project_id)
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        taskset_dir, path = _taskset_path(home, project["id"], body.name)
        tasks, errors = parse_jsonl_text(body.content)
        if errors:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": errors[0]["error"], "line": errors[0]["line"]})
        if not tasks:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": "taskset is empty"})
        try:
            path = write_taskset(
                tasks,
                path,
                allowed_root=taskset_dir,
                force=body.overwrite,
            )
        except PermissionError as exc:
            raise HTTPException(403, detail={"code": "WRITE_DENIED", "message": str(exc)}) from exc
        except FileExistsError as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        try:
            written, written_hash = read_taskset(path)
        except (OSError, UnicodeDecodeError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        version, created = record_version(
            store,
            project_id=project["id"],
            taskset_name=path.name,
            content=written,
            source="save",
            content_hash_value=written_hash,
        )
        return ok(
            {
                "path": str(path),
                "count": len(tasks),
                "version_id": version["id"],
                "version": version["version"],
                "content_hash": version["content_hash"],
                "version_created": created,
            }
        )

    @app.patch("/api/projects/{project_id}/tasksets/{name}")
    def rename_project_taskset(project_id: str, name: str, body: TasksetRenameIn) -> dict[str, Any]:
        project = store.get_project(project_id)
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        _root, source = _taskset_path(home, project["id"], name)
        if not source.is_file():
            raise HTTPException(404, detail={"code": "TASKSET_NOT_FOUND", "message": f"taskset not found: {name}"})
        new_name = _validate_taskset_name(body.new_name)
        _root, destination = _taskset_path(home, project["id"], new_name)
        if destination.exists():
            raise HTTPException(409, detail={"code": "TASKSET_EXISTS", "message": f"taskset already exists: {new_name}"})
        source_meta = meta_path(source)
        destination_meta = meta_path(destination)
        if source_meta.exists() and destination_meta.exists():
            raise HTTPException(
                409,
                detail={"code": "TASKSET_EXISTS", "message": f"gate sidecar already exists: {destination_meta.name}"},
            )
        try:
            source.rename(destination)
        except FileNotFoundError as exc:
            raise HTTPException(404, detail={"code": "TASKSET_NOT_FOUND", "message": f"taskset not found: {name}"}) from exc
        except FileExistsError as exc:
            raise HTTPException(409, detail={"code": "TASKSET_EXISTS", "message": f"taskset already exists: {new_name}"}) from exc
        except OSError as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        if source_meta.exists():
            try:
                source_meta.rename(destination_meta)
            except OSError as exc:
                destination.rename(source)
                raise HTTPException(
                    400,
                    detail={"code": "INVALID_ARGUMENT", "message": f"failed to move gate sidecar: {exc}"},
                ) from exc
        store.reassign_run_taskset(
            project_id=project["id"],
            old_path=_path_key(str(source)),
            new_path=_path_key(str(destination)),
            new_name=new_name,
        )
        version_stats = store.rename_taskset_versions(
            project_id=project["id"], old_name=source.name, new_name=new_name
        )
        return ok(
            {
                "name": new_name,
                "old_name": source.name,
                "path": str(destination),
                "versions": version_stats,
            }
        )

    @app.delete("/api/projects/{project_id}/tasksets/{name}")
    def delete_project_taskset(project_id: str, name: str) -> dict[str, Any]:
        project = store.get_project(project_id)
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        _root, path = _taskset_path(home, project["id"], name)
        try:
            path.unlink()
        except FileNotFoundError as exc:
            raise HTTPException(404, detail={"code": "TASKSET_NOT_FOUND", "message": f"taskset not found: {name}"}) from exc
        except OSError as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        sidecar = meta_path(path)
        if sidecar.exists():
            try:
                sidecar.unlink()
            except OSError:
                pass
        return ok(
            {
                "deleted": name,
                "path": str(path),
                "versions_kept": store.count_taskset_versions(project_id=project["id"], taskset_name=name),
            }
        )

    def _gate_target(project_id: str, name: str) -> tuple[dict[str, Any], Path]:
        project = store.get_project(project_id)
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        _root, path = _taskset_path(home, project["id"], name)
        if not path.is_file():
            raise HTTPException(404, detail={"code": "TASKSET_NOT_FOUND", "message": f"taskset not found: {name}"})
        sidecar = meta_path(path)
        if sidecar.is_symlink():
            raise HTTPException(403, detail={"code": "WRITE_DENIED", "message": f"gate sidecar is a symlink: {sidecar.name}"})
        return project, path

    def _gate_payload(path: Path) -> dict[str, Any]:
        gate, error = load_gate(path)
        if error:
            raise HTTPException(400, detail={"code": "INVALID_GATE", "message": error})
        return {
            "name": path.name,
            "path": str(path),
            "gate": gate.to_dict() if gate is not None else None,
            "defaults": GateConfig().to_dict(),
        }

    @app.get("/api/projects/{project_id}/tasksets/{name}/gate")
    def get_taskset_gate(project_id: str, name: str) -> dict[str, Any]:
        _project, path = _gate_target(project_id, name)
        return ok(_gate_payload(path))

    @app.put("/api/projects/{project_id}/tasksets/{name}/gate")
    def put_taskset_gate(project_id: str, name: str, body: GateIn) -> dict[str, Any]:
        _project, path = _gate_target(project_id, name)
        config = GateConfig.from_dict(body.model_dump())
        if config.errors:
            raise HTTPException(
                400,
                detail={"code": "INVALID_GATE", "message": "; ".join(config.errors)},
            )
        if config.is_empty():
            clear_gate(path)
        else:
            try:
                write_gate(path, config)
            except OSError as exc:
                raise HTTPException(400, detail={"code": "INVALID_GATE", "message": str(exc)}) from exc
        return ok(_gate_payload(path))

    @app.delete("/api/projects/{project_id}/tasksets/{name}/gate")
    def delete_taskset_gate(project_id: str, name: str) -> dict[str, Any]:
        _project, path = _gate_target(project_id, name)
        deleted = clear_gate(path)
        return ok({"name": name, "deleted": deleted})

    def _version_target(project_id: str, name: str) -> dict[str, Any]:
        project = store.get_project(project_id)
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        _validate_taskset_name(name)
        return project

    def _version_or_404(project_id: str, name: str, version_id: str) -> dict[str, Any]:
        row = store.get_taskset_version(version_id)
        if row is None or row["project_id"] != project_id or row["taskset_name"] != name:
            raise HTTPException(404, detail={"code": "VERSION_NOT_FOUND", "message": f"taskset version not found: {version_id}"})
        return row

    def _compare_side(project_id: str, name: str, ref: str) -> dict[str, Any]:
        if ref == "current":
            path = _taskset_dir(home, project_id) / name
            if not path.is_file():
                raise HTTPException(404, detail={"code": "TASKSET_NOT_FOUND", "message": f"taskset not found: {name}"})
            try:
                content, hash_value = read_taskset(path)
            except (OSError, UnicodeDecodeError) as exc:
                raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
            tasks, errors = parse_jsonl_text(content)
            if errors:
                raise HTTPException(
                    400,
                    detail={"code": "INVALID_ARGUMENT", "message": errors[0]["error"], "line": errors[0]["line"]},
                )
            return {
                "id": "current",
                "version": None,
                "content_hash": hash_value,
                "task_count": len(tasks),
                "created_at": None,
                "label": "当前文件",
                "tasks": tasks,
            }
        row = _version_or_404(project_id, name, ref)
        tasks, errors = parse_jsonl_text(row["content"])
        if errors:
            raise HTTPException(
                400,
                detail={"code": "INVALID_ARGUMENT", "message": errors[0]["error"], "line": errors[0]["line"]},
            )
        return {
            "id": row["id"],
            "version": row["version"],
            "content_hash": row["content_hash"],
            "task_count": row["task_count"],
            "created_at": row["created_at"],
            "label": f"v{row['version']}",
            "tasks": tasks,
        }

    @app.get("/api/projects/{project_id}/tasksets/{name}/versions")
    def list_taskset_versions(project_id: str, name: str) -> dict[str, Any]:
        project = _version_target(project_id, name)
        state = _taskset_file_state(home, store, project["id"], name)
        stats = _version_run_stats(store, project["id"])
        versions = []
        for item in state.pop("versions"):
            entry = stats.get(item["id"], {"run_count": 0, "last_run": None})
            versions.append(
                {
                    **item,
                    "run_count": entry["run_count"],
                    "last_run": _run_brief(entry["last_run"]) if entry["last_run"] is not None else None,
                    "is_current": item["id"] == state["current_version_id"],
                }
            )
        return ok({**state, "version_count": len(versions), "versions": versions})

    @app.get("/api/projects/{project_id}/tasksets/{name}/versions/compare")
    def compare_taskset_versions(
        project_id: str,
        name: str,
        from_version: str = Query(alias="from"),
        to_version: str = Query(alias="to"),
    ) -> dict[str, Any]:
        project = _version_target(project_id, name)
        left = _compare_side(project["id"], name, from_version)
        right = _compare_side(project["id"], name, to_version)
        result = diff_tasks(left.pop("tasks"), right.pop("tasks"))
        return ok({"taskset_name": name, "from": left, "to": right, **result})

    @app.get("/api/projects/{project_id}/tasksets/{name}/versions/{version_id}")
    def get_taskset_version(project_id: str, name: str, version_id: str) -> dict[str, Any]:
        project = _version_target(project_id, name)
        row = _version_or_404(project["id"], name, version_id)
        tasks, errors = parse_jsonl_text(row["content"])
        return ok({**row, "tasks": tasks, "errors": errors})

    @app.get("/api/runs")
    def list_runs(project_id: str | None = None, taskset: str | None = None, limit: int = 50) -> dict[str, Any]:
        if project_id is not None and store.get_project(project_id) is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        runs = store.list_runs(project_id=project_id)
        if taskset:
            wanted = _path_key(taskset)
            runs = [run for run in runs if run["taskset_path"] and _path_key(run["taskset_path"]) == wanted]
        return ok(runs[: max(1, min(int(limit), 200))])

    @app.post("/api/runs", status_code=202)
    def create_run(body: RunIn) -> dict[str, Any]:
        project = store.get_project(body.project_id)
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {body.project_id}"})
        target = next((item for item in project["targets"] if item["name"] == body.target), None)
        if target is None:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": f"unknown target: {body.target}"})

        if body.taskset_version_id:
            version = store.get_taskset_version(body.taskset_version_id)
            if version is None or version["project_id"] != project["id"]:
                raise HTTPException(
                    404,
                    detail={"code": "VERSION_NOT_FOUND", "message": f"taskset version not found: {body.taskset_version_id}"},
                )
            taskset_name = version["taskset_name"]
            taskset = (
                Path(body.taskset).expanduser().resolve()
                if body.taskset
                else _taskset_dir(home, project["id"]) / taskset_name
            )
            content = version["content"]
            content_hash_value = version["content_hash"]
            version_id = version["id"]
            version_number = version["version"]
        else:
            if not body.taskset:
                raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": "taskset is required"})
            taskset = Path(body.taskset).expanduser().resolve()
            if not taskset.is_file():
                raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": f"taskset not found: {taskset}"})
            try:
                content, content_hash_value = read_taskset(taskset)
            except (OSError, UnicodeDecodeError) as exc:
                raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
            taskset_name = taskset.name
            version, _created = record_version(
                store,
                project_id=project["id"],
                taskset_name=taskset_name,
                content=content,
                source="run",
                content_hash_value=content_hash_value,
            )
            version_id = version["id"]
            version_number = version["version"]

        tasks, errors = parse_jsonl_text(content)
        if errors:
            raise HTTPException(
                400,
                detail={"code": "INVALID_ARGUMENT", "message": errors[0]["error"], "line": errors[0]["line"]},
            )
        if not tasks:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": "taskset is empty"})

        gate_snapshot: dict[str, Any] = {"gate": None, "error": ""}
        if taskset.is_file():
            gate, gate_error = load_gate(taskset)
            gate_snapshot = {"gate": gate.to_dict() if gate is not None else None, "error": gate_error}

        try:
            preflight_target(target)
        except TargetValidationError as exc:
            raise HTTPException(409, detail={"code": exc.code, "message": str(exc)}) from exc
        budget_payload = body.budget.model_dump(exclude_none=True) if body.budget else {}
        try:
            run = store.create_run(
                project_id=project["id"],
                target_id=target["id"],
                taskset_path=str(taskset),
                taskset_version_id=version_id,
                taskset_hash=content_hash_value,
                taskset_name=taskset_name,
                taskset_version=version_number,
                gate_config_json=json.dumps(gate_snapshot, ensure_ascii=False),
                budget_json=json.dumps(budget_payload, ensure_ascii=False),
                trials=body.trials,
            )
        except RunBusyError as exc:
            raise HTTPException(
                409,
                detail={
                    "code": "RUN_BUSY",
                    "message": f"target already has an active run: {body.target}",
                    "target_id": exc.target_id,
                    "active_run_id": exc.run_id,
                },
            ) from exc
        worker.start(run["id"])
        return ok(_enrich_run(store, store.get_run(run["id"])))

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(404, detail={"code": "RUN_NOT_FOUND", "message": f"run not found: {run_id}"})
        return ok(_enrich_run(store, run))

    @app.get("/api/runs/{run_id}/report")
    def get_report(run_id: str) -> dict[str, Any]:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(404, detail={"code": "RUN_NOT_FOUND", "message": f"run not found: {run_id}"})
        if not run["report_path"]:
            raise HTTPException(409, detail={"code": "TARGET_UNAVAILABLE", "message": f"run has no report yet: {run['status']}"})
        return ok(json.loads(Path(run["report_path"]).read_text(encoding="utf-8")))

    @app.get("/api/runs/{run_id}/attribution")
    def get_attribution(run_id: str) -> dict[str, Any]:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(404, detail={"code": "RUN_NOT_FOUND", "message": f"run not found: {run_id}"})
        if not run["report_path"]:
            raise HTTPException(409, detail={"code": "REPORT_NOT_READY", "message": f"run has no report yet: {run['status']}"})
        try:
            report = json.loads(Path(run["report_path"]).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        existing = report.get("attribution")
        if isinstance(existing, dict):
            return ok(existing)
        tasks: list[dict[str, Any]] = []
        snapshot = store.get_taskset_version(run["taskset_version_id"]) if run.get("taskset_version_id") else None
        if snapshot is not None:
            tasks, _errors = parse_jsonl_text(snapshot["content"])
        if not tasks:
            try:
                tasks = load_tasks(run["taskset_path"])
            except (OSError, ValueError):
                tasks = []
        return ok(attribute_report(report, tasks))

    @app.get("/api/runs/{run_id}/suggestions")
    def get_suggestions(run_id: str, refresh: bool = False) -> dict[str, Any]:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(404, detail={"code": "RUN_NOT_FOUND", "message": f"run not found: {run_id}"})
        if not run["report_path"]:
            raise HTTPException(409, detail={"code": "REPORT_NOT_READY", "message": f"run has no report yet: {run['status']}"})
        try:
            return ok(suggestions_for_run(store, run, refresh=refresh))
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc

    @app.get("/api/candidates/{candidate_id}")
    def get_candidate(candidate_id: str) -> dict[str, Any]:
        candidate = store.get_candidate(candidate_id)
        if candidate is None:
            raise HTTPException(404, detail={"code": "CANDIDATE_NOT_FOUND", "message": f"candidate not found: {candidate_id}"})
        return ok(candidate)

    @app.patch("/api/candidates/{candidate_id}")
    def patch_candidate(candidate_id: str, body: CandidatePatch) -> dict[str, Any]:
        if body.status not in {"proposed", "accepted", "dismissed"}:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": f"unsupported status: {body.status}"})
        current = store.get_candidate(candidate_id)
        if current is None:
            raise HTTPException(404, detail={"code": "CANDIDATE_NOT_FOUND", "message": f"candidate not found: {candidate_id}"})
        if current["status"] in {"applied", "exported"}:
            verb = "写回" if current["status"] == "applied" else "导出"
            raise HTTPException(
                409,
                detail={
                    "code": "CANDIDATE_LOCKED",
                    "message": f"候选已{verb}，状态已锁定，不能改为 {body.status}",
                },
            )
        candidate = store.set_candidate_status(candidate_id, body.status)
        if candidate is None:
            raise HTTPException(404, detail={"code": "CANDIDATE_NOT_FOUND", "message": f"candidate not found: {candidate_id}"})
        return ok(candidate)

    @app.post("/api/candidates/{candidate_id}/verify")
    def verify(
        candidate_id: str,
        max_affected: int | None = None,
        max_regression: int | None = None,
        max_holdout: int | None = None,
        min_delta: float | None = None,
    ) -> dict[str, Any]:
        overrides = {
            "max_affected": max_affected,
            "max_regression": max_regression,
            "max_holdout": max_holdout,
            "min_delta": min_delta,
        }
        try:
            return ok(verify_candidate_by_id(store, candidate_id, max_tasks=3, overrides=overrides))
        except KeyError as exc:
            raise HTTPException(404, detail={"code": "CANDIDATE_NOT_FOUND", "message": f"candidate not found: {candidate_id}"}) from exc
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc

    @app.post("/api/candidates/{candidate_id}/export")
    def export(candidate_id: str) -> dict[str, Any]:
        try:
            return ok(export_candidate_by_id(store, home, candidate_id))
        except KeyError as exc:
            raise HTTPException(404, detail={"code": "CANDIDATE_NOT_FOUND", "message": f"candidate not found: {candidate_id}"}) from exc
        except ValueError as exc:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": str(exc)}) from exc

    @app.post("/api/candidates/{candidate_id}/apply", status_code=202)
    def apply_candidate(candidate_id: str, body: ApplyIn) -> dict[str, Any]:
        try:
            result = apply_candidate_by_id(store, home, candidate_id, confirm=body.confirm)
        except KeyError as exc:
            raise HTTPException(404, detail={"code": "CANDIDATE_NOT_FOUND", "message": f"candidate not found: {candidate_id}"}) from exc
        except WriteBackError as exc:
            detail = {"code": exc.code, "message": str(exc), **exc.detail}
            raise HTTPException(exc.status_code, detail=detail) from exc
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        if result["change"].get("target_lifecycle") != "external":
            change_worker.start(result["change"]["id"])
        return ok(result)

    @app.post("/api/changes/{change_id}/rollback")
    def rollback_change(change_id: str, body: RollbackIn) -> dict[str, Any]:
        try:
            result = rollback_change_by_id(store, home, change_id, confirm=body.confirm, force=body.force)
        except KeyError as exc:
            raise HTTPException(404, detail={"code": "CHANGE_NOT_FOUND", "message": f"change not found: {change_id}"}) from exc
        except WriteBackError as exc:
            detail = {"code": exc.code, "message": str(exc), **exc.detail}
            raise HTTPException(exc.status_code, detail=detail) from exc
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        return ok(result)

    @app.post("/api/changes/{change_id}/evaluate", status_code=202)
    def reevaluate_change(change_id: str) -> dict[str, Any]:
        try:
            result = reevaluate_change_by_id(store, change_id)
        except KeyError as exc:
            raise HTTPException(404, detail={"code": "CHANGE_NOT_FOUND", "message": f"change not found: {change_id}"}) from exc
        except WriteBackError as exc:
            detail = {"code": exc.code, "message": str(exc), **exc.detail}
            raise HTTPException(exc.status_code, detail=detail) from exc
        change_worker.start(change_id)
        return ok(result)

    @app.get("/api/projects/{project_id}/changes")
    def list_changes(project_id: str, status: str | None = None, limit: int = 100) -> dict[str, Any]:
        if store.get_project(project_id) is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        return ok(list_project_changes(store, project_id, status=status, limit=limit))

    @app.get("/api/changes/{change_id}")
    def get_change(change_id: str) -> dict[str, Any]:
        try:
            return ok(get_change_detail(store, change_id))
        except KeyError as exc:
            raise HTTPException(404, detail={"code": "CHANGE_NOT_FOUND", "message": f"change not found: {change_id}"}) from exc

    @app.post("/api/runs/{run_id}/ablation")
    def run_ablation(run_id: str) -> dict[str, Any]:
        if store.get_run(run_id) is None:
            raise HTTPException(404, detail={"code": "RUN_NOT_FOUND", "message": f"run not found: {run_id}"})
        try:
            return ok(experience_ablation(store, run_id, max_tasks=3))
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc

    def experience_or_404(experience_id: int) -> dict[str, Any]:
        item = store.get_experience(experience_id)
        if item is None:
            raise HTTPException(
                404,
                detail={"code": "EXPERIENCE_NOT_FOUND", "message": f"experience not found: {experience_id}"},
            )
        return item

    def experience_payload(item: dict[str, Any]) -> dict[str, Any]:
        project = store.get_project(str(item["project_id"]))
        return {**item, "project_name": project["name"] if project else item["project_id"]}

    @app.get("/api/projects/{project_id}/experience")
    def list_experience(project_id: str, q: str = "", limit: int = 10) -> dict[str, Any]:
        if store.get_project(project_id) is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        rows = store.search_experience(project_id, q, limit=limit) if q else store.list_experience(project_id, limit=limit)
        return ok(rows)

    @app.get("/api/experience")
    def list_all_experience(
        project_id: str | None = None,
        q: str = "",
        status: str | None = None,
        kind: str | None = None,
        tag: str | None = None,
        scope: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        if project_id is not None and store.get_project(project_id) is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        capped = max(1, min(int(limit), 500))
        if q:
            rows = store.search_experience(
                project_id, q, limit=capped, status=status or "active", scope=scope
            )
        else:
            rows = store.list_experience(
                project_id, status=status, kind=kind, tag=tag, scope=scope, limit=capped
            )
        return ok([experience_payload(row) for row in rows])

    @app.post("/api/experience", status_code=201)
    def create_experience(body: ExperienceIn) -> dict[str, Any]:
        if store.get_project(body.project_id) is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {body.project_id}"})
        title = body.title.strip()
        lesson = body.lesson.strip()
        if not title or not lesson:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": "title and lesson are required"})
        item = store.create_experience(
            project_id=body.project_id,
            title=title,
            lesson=lesson,
            category=body.category,
            kind=body.kind,
            status=body.status,
            tags=body.tags,
            confidence=body.confidence,
            applicability=body.applicability,
        )
        return ok(experience_payload(item))

    @app.patch("/api/experience/{experience_id}")
    def patch_experience(experience_id: int, body: ExperiencePatch) -> dict[str, Any]:
        experience_or_404(experience_id)
        fields = body.model_dump(exclude_none=True)
        if "title" in fields:
            fields["title"] = str(fields["title"]).strip()
            if not fields["title"]:
                raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": "title cannot be empty"})
        if "lesson" in fields:
            fields["lesson"] = str(fields["lesson"]).strip()
            if not fields["lesson"]:
                raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": "lesson cannot be empty"})
        if "scope" in fields and fields["scope"] not in {"project", "global"}:
            raise HTTPException(
                400,
                detail={"code": "INVALID_ARGUMENT", "message": "scope must be 'project' or 'global'"},
            )
        updated = store.update_experience(experience_id, **fields)
        return ok(experience_payload(updated or experience_or_404(experience_id)))

    @app.delete("/api/experience/{experience_id}")
    def delete_experience(experience_id: int) -> dict[str, Any]:
        experience_or_404(experience_id)
        store.delete_experience(experience_id)
        return ok({"id": experience_id, "deleted": True})

    @app.post("/api/experience/{experience_id}/merge")
    def merge_experience(experience_id: int, body: ExperienceMergeIn) -> dict[str, Any]:
        experience_or_404(experience_id)
        experience_or_404(body.target_id)
        try:
            merged = store.merge_experience(experience_id, body.target_id)
        except ValueError as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        return ok(experience_payload(merged))

    def _experience_version_or_404(experience_id: int, version_id: str) -> dict[str, Any]:
        row = store.get_experience_version(version_id)
        if row is None or int(row["experience_id"]) != int(experience_id):
            raise HTTPException(
                404,
                detail={"code": "VERSION_NOT_FOUND", "message": f"experience version not found: {version_id}"},
            )
        return row

    def _experience_compare_side(experience_id: int, ref: str) -> dict[str, Any]:
        if ref == "current":
            item = experience_or_404(experience_id)
            snapshot = experience_snapshot(item)
            return {
                "version_id": "current",
                "version": None,
                "content": snapshot,
                "content_hash": experience_content_hash(snapshot),
                "created_at": item.get("updated_at") or item.get("created_at"),
                "label": "当前",
                "source": "current",
                "is_current": True,
            }
        row = _experience_version_or_404(experience_id, ref)
        return {
            "version_id": row["id"],
            "version": row["version"],
            "content": row["content"],
            "content_hash": row["content_hash"],
            "created_at": row["created_at"],
            "label": f"v{row['version']}",
            "source": row["source"],
            "is_current": False,
        }

    @app.get("/api/experience/{experience_id}/versions")
    def list_experience_versions(experience_id: int) -> dict[str, Any]:
        experience_or_404(experience_id)
        item = experience_or_404(experience_id)
        current_hash = experience_content_hash(experience_snapshot(item))
        versions = []
        for row in store.list_experience_versions(experience_id):
            entry = {
                **row,
                "source_label": experience_source_label(row["source"]),
                "is_current": row["content_hash"] == current_hash,
            }
            versions.append(entry)
        return ok({"version_count": len(versions), "versions": versions})

    @app.get("/api/experience/{experience_id}/versions/compare")
    def compare_experience_versions(
        experience_id: int,
        from_version: str = Query(alias="from"),
        to_version: str = Query(alias="to"),
    ) -> dict[str, Any]:
        experience_or_404(experience_id)
        left = _experience_compare_side(experience_id, from_version)
        right = _experience_compare_side(experience_id, to_version)
        diff = render_experience_diff(left["content"], right["content"])
        return ok({"from": left, "to": right, **diff})

    @app.get("/api/experience/{experience_id}/versions/{version_id}")
    def get_experience_version(experience_id: int, version_id: str) -> dict[str, Any]:
        experience_or_404(experience_id)
        row = _experience_version_or_404(experience_id, version_id)
        return ok({**row, "source_label": experience_source_label(row["source"])})

    @app.post("/api/experience/{experience_id}/restore")
    def restore_experience(experience_id: int, body: ExperienceRestoreIn) -> dict[str, Any]:
        experience_or_404(experience_id)
        version = _experience_version_or_404(experience_id, body.version_id)
        fields = {key: value for key, value in version["content"].items() if value is not None}
        updated = store.update_experience(experience_id, source="restore", **fields)
        return ok(experience_payload(updated or experience_or_404(experience_id)))

    @app.get("/api/runs/{run_id}/events")
    def list_events(run_id: str, after: int = 0) -> dict[str, Any]:
        if store.get_run(run_id) is None:
            raise HTTPException(404, detail={"code": "RUN_NOT_FOUND", "message": f"run not found: {run_id}"})
        return ok(store.list_events(run_id, after=after))

    @app.get("/api/runs/{run_id}/events/stream")
    def stream_events(run_id: str, after: int = 0) -> StreamingResponse:
        if store.get_run(run_id) is None:
            raise HTTPException(404, detail={"code": "RUN_NOT_FOUND", "message": f"run not found: {run_id}"})

        def generate():
            last = int(after)
            while True:
                events = store.list_events(run_id, after=last)
                for event in events:
                    last = event["seq"]
                    payload = json.dumps(event["payload"], ensure_ascii=False)
                    yield f"id: {event['seq']}\nevent: {event['type']}\ndata: {payload}\n\n"
                run = store.get_run(run_id)
                if run is not None and run["status"] in _TERMINAL and not events:
                    return
                time.sleep(0.4)

        return StreamingResponse(generate(), media_type="text/event-stream")

    @app.delete("/api/runs/{run_id}")
    def cancel_run(run_id: str) -> dict[str, Any]:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(404, detail={"code": "RUN_NOT_FOUND", "message": f"run not found: {run_id}"})
        worker.cancel(run_id)
        return ok({"run_id": run_id, "cancel_requested": True})

    return app


def _spec_from_path(path: Path, home: Path) -> ProjectSpec:
    """Resolve a manifest file or auto-discover a project directory."""
    if path.is_dir():
        discovery = discover_project(path)
        if discovery.existing_manifest is not None:
            return ProjectSpec.from_file(discovery.existing_manifest)
        if not discovery.writable:
            raise ValueError("无法自动识别项目：" + "；".join(discovery.warnings or discovery.notes))
        manifest_path = write_manifest(discovery, default_manifest_path(discovery, home))
        return ProjectSpec.from_file(manifest_path)
    return ProjectSpec.from_file(path)


def _register_spec(store: Store, spec: ProjectSpec) -> dict[str, Any]:
    project = store.add_project(
        name=spec.name,
        root=str(spec.root),
        manifest_path=str(spec.manifest_path),
        manifest=_public_manifest(spec),
    )
    for name, target in spec.targets.items():
        lifecycle = "managed" if target.type in {"process_http", "process"} else "external"
        store.add_target(
            project_id=project["id"],
            name=name,
            type_=target.type,
            lifecycle=lifecycle,
            config=_public_target_config(target.config),
        )
    return store.get_project(project["id"]) or project


def _public_manifest(spec: ProjectSpec) -> dict[str, Any]:
    return {
        "id": spec.id,
        "name": spec.name,
        "root": str(spec.root),
        "manifest_path": str(spec.manifest_path),
        "targets": {name: {"type": target.type} for name, target in spec.targets.items()},
        "surfaces": spec.surfaces,
        "safety": spec.safety,
    }


def _public_target_config(config: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in config.items() if key != "api_key"}
