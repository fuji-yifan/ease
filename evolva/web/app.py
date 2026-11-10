from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from evolva.compat import resolve_db_path, resolve_home
from evolva.project.discover import (
    default_manifest_path,
    discover_project,
    resolve_input_path,
    write_manifest,
)
from evolva.project.manifest import ProjectSpec
from evolva.project.safety import PathGuard, UnsafePathError
from evolva.project.scanner import scan_surfaces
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
from evolva.web.store import Store
from evolva.web.worker import RunWorker, load_tasks

_TERMINAL = {"finished", "error", "cancelled"}


class ProjectIn(BaseModel):
    path: str


class RunIn(BaseModel):
    project_id: str
    target: str
    taskset: str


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


def _taskset_entry(path: Path) -> dict[str, Any]:
    try:
        count = len(load_tasks(path))
    except (OSError, ValueError):
        count = 0
    stat = path.stat()
    return {
        "name": path.name,
        "path": str(path),
        "count": count,
        "size_bytes": stat.st_size,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stat.st_mtime)),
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
    change_worker.recover()
    app = FastAPI(title="EASE", version="0.1.0")
    app.state.store = store
    app.state.worker = worker
    app.state.change_worker = change_worker
    app.state.clinic_home = home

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
        entries: list[dict[str, Any]] = []
        if root.is_dir():
            for item in root.iterdir():
                if item.is_symlink() or not item.is_file():
                    continue
                if not _TASKSET_NAME.match(item.name) or ".." in item.name:
                    continue
                entries.append(_taskset_entry(item))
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
        return ok({"path": str(path), "count": len(tasks)})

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
        try:
            source.rename(destination)
        except FileNotFoundError as exc:
            raise HTTPException(404, detail={"code": "TASKSET_NOT_FOUND", "message": f"taskset not found: {name}"}) from exc
        except FileExistsError as exc:
            raise HTTPException(409, detail={"code": "TASKSET_EXISTS", "message": f"taskset already exists: {new_name}"}) from exc
        except OSError as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        return ok({"name": new_name, "old_name": source.name, "path": str(destination)})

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
        return ok({"deleted": name, "path": str(path)})

    @app.post("/api/runs", status_code=202)
    def create_run(body: RunIn) -> dict[str, Any]:
        project = store.get_project(body.project_id)
        if project is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {body.project_id}"})
        target = next((item for item in project["targets"] if item["name"] == body.target), None)
        if target is None:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": f"unknown target: {body.target}"})
        taskset = Path(body.taskset).expanduser().resolve()
        if not taskset.exists():
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": f"taskset not found: {taskset}"})
        try:
            if not load_tasks(taskset):
                raise ValueError("taskset is empty")
        except (ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(400, detail={"code": "INVALID_ARGUMENT", "message": str(exc)}) from exc
        run = store.create_run(project_id=project["id"], target_id=target["id"], taskset_path=str(taskset))
        worker.start(run["id"])
        return ok(store.get_run(run["id"]))

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(404, detail={"code": "RUN_NOT_FOUND", "message": f"run not found: {run_id}"})
        return ok(run)

    @app.get("/api/runs/{run_id}/report")
    def get_report(run_id: str) -> dict[str, Any]:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(404, detail={"code": "RUN_NOT_FOUND", "message": f"run not found: {run_id}"})
        if not run["report_path"]:
            raise HTTPException(409, detail={"code": "TARGET_UNAVAILABLE", "message": f"run has no report yet: {run['status']}"})
        return ok(json.loads(Path(run["report_path"]).read_text(encoding="utf-8")))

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

    @app.get("/api/projects/{project_id}/candidates")
    def list_candidates(project_id: str, status: str | None = None) -> dict[str, Any]:
        if store.get_project(project_id) is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        return ok(store.list_candidates(project_id=project_id, status=status))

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
        candidate = store.set_candidate_status(candidate_id, body.status)
        if candidate is None:
            raise HTTPException(404, detail={"code": "CANDIDATE_NOT_FOUND", "message": f"candidate not found: {candidate_id}"})
        return ok(candidate)

    @app.post("/api/candidates/{candidate_id}/verify")
    def verify(candidate_id: str) -> dict[str, Any]:
        try:
            return ok(verify_candidate_by_id(store, candidate_id, max_tasks=3))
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

    @app.get("/api/projects/{project_id}/experience")
    def list_experience(project_id: str, q: str = "", limit: int = 10) -> dict[str, Any]:
        if store.get_project(project_id) is None:
            raise HTTPException(404, detail={"code": "PROJECT_NOT_FOUND", "message": f"project not found: {project_id}"})
        rows = store.search_experience(project_id, q, limit=limit) if q else store.list_experience(project_id, limit=limit)
        return ok(rows)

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
