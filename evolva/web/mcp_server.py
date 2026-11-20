from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, TextIO

from evolva.compat import resolve_db_path, resolve_home
from evolva.project.manifest import ProjectSpec
from evolva.project.taskset_gen import LLMGenerationError, generate_tasks
from evolva.web.service import suggestions_for_run, verify_candidate_by_id
from evolva.web.store import RunBusyError, Store
from evolva.web.worker import RunWorker, load_tasks

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "ease", "version": "0.1.0"}
_TERMINAL = {"finished", "error", "cancelled"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_projects",
        "description": "List registered EASE projects.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_tasksets",
        "description": "List task-set JSONL paths used by a project.",
        "inputSchema": {
            "type": "object",
            "properties": {"project_id": {"type": "string"}},
            "required": ["project_id"],
        },
    },
    {
        "name": "run_eval",
        "description": "Start an evaluation run and optionally wait for it to finish.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "target": {"type": "string"},
                "taskset": {"type": "string"},
                "wait": {"type": "boolean", "default": True},
                "timeout_s": {"type": "number", "default": 120},
            },
            "required": ["project_id", "target", "taskset"],
        },
    },
    {
        "name": "get_report",
        "description": "Return the report payload of a finished run.",
        "inputSchema": {
            "type": "object",
            "properties": {"run_id": {"type": "string"}},
            "required": ["run_id"],
        },
    },
    {
        "name": "propose_candidate",
        "description": "Generate or return read-only improvement candidates for a run.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "refresh": {"type": "boolean", "default": False},
            },
            "required": ["run_id"],
        },
    },
    {
        "name": "generate_taskset",
        "description": "Generate a draft taskset (JSONL) for a project; returns content and never writes files.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "mode": {"type": "string", "enum": ["rules", "auto", "llm"], "default": "rules"},
                "limit": {"type": "integer", "default": 12},
            },
            "required": ["project_id"],
        },
    },
    {
        "name": "verify_candidate",
        "description": "Shadow-rerun affected tasks with candidate guidance; never writes project files.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "candidate_id": {"type": "string"},
                "max_tasks": {"type": "integer", "default": 3},
            },
            "required": ["candidate_id"],
        },
    },
]


class ClinicMCPServer:
    """Minimal MCP stdio server exposing the clinic as JSON-RPC tools."""

    def __init__(self, store: Store, worker: RunWorker):
        self.store = store
        self.worker = worker

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = str(message.get("method") or "")
        request_id = message.get("id")
        if request_id is None:
            return None  # notification
        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                }
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = self._call_tool(message.get("params") or {})
            elif method == "ping":
                result = {}
            else:
                return _error(request_id, -32601, f"method not found: {method}")
        except (KeyError, ValueError, FileNotFoundError, json.JSONDecodeError) as exc:
            return _error(request_id, -32602, str(exc))
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise ValueError("tools/call arguments must be an object")
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            raise ValueError(f"unknown tool: {name}")
        payload = handler(arguments)
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
        return {"content": [{"type": "text", "text": text}], "isError": False}

    # -- tools ----------------------------------------------------------

    def _tool_list_projects(self, arguments: dict[str, Any]) -> Any:
        return [
            {"id": item["id"], "name": item["name"], "root": item["root"], "targets": [t["name"] for t in item["targets"]]}
            for item in self.store.list_projects()
        ]

    def _tool_list_tasksets(self, arguments: dict[str, Any]) -> Any:
        project_id = _required(arguments, "project_id")
        runs = self.store.list_runs(project_id=project_id)
        return sorted({str(item["taskset_path"]) for item in runs})

    def _tool_run_eval(self, arguments: dict[str, Any]) -> Any:
        project_id = _required(arguments, "project_id")
        target_name = _required(arguments, "target")
        taskset = Path(_required(arguments, "taskset")).expanduser().resolve()
        project = self.store.get_project(project_id)
        if project is None:
            raise ValueError(f"project not found: {project_id}")
        target = next((item for item in project["targets"] if item["name"] == target_name), None)
        if target is None:
            raise ValueError(f"unknown target: {target_name}")
        if not load_tasks(taskset):
            raise ValueError("taskset is empty")
        try:
            run = self.store.create_run(
                project_id=project_id, target_id=target["id"], taskset_path=str(taskset)
            )
        except RunBusyError as exc:
            raise ValueError(f"target already has an active run: {target_name}") from exc
        self.worker.start(run["id"])
        if not bool(arguments.get("wait", True)):
            return self.store.get_run(run["id"])
        timeout_s = float(arguments.get("timeout_s", 120))
        deadline = time.time() + max(1.0, timeout_s)
        while time.time() < deadline:
            current = self.store.get_run(run["id"])
            if current is not None and current["status"] in _TERMINAL:
                return current
            time.sleep(0.2)
        return {"run_id": run["id"], "status": "timeout", "detail": f"run still active after {timeout_s}s"}

    def _tool_generate_taskset(self, arguments: dict[str, Any]) -> Any:
        project_id = _required(arguments, "project_id")
        project = self.store.get_project(project_id)
        if project is None:
            raise ValueError(f"project not found: {project_id}")
        spec = ProjectSpec.from_file(project["manifest_path"])
        try:
            draft = generate_tasks(
                spec,
                mode=str(arguments.get("mode", "rules")),
                limit=int(arguments.get("limit", 12)),
                clinic_home=self.worker.clinic_home,
            )
        except LLMGenerationError as exc:
            raise ValueError(str(exc)) from exc
        return draft.to_dict()

    def _tool_get_report(self, arguments: dict[str, Any]) -> Any:
        run_id = _required(arguments, "run_id")
        run = self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"run not found: {run_id}")
        if not run["report_path"]:
            raise ValueError(f"run has no report yet: {run['status']}")
        return json.loads(Path(run["report_path"]).read_text(encoding="utf-8"))

    def _tool_propose_candidate(self, arguments: dict[str, Any]) -> Any:
        run_id = _required(arguments, "run_id")
        run = self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"run not found: {run_id}")
        if not run["report_path"]:
            raise ValueError(f"run has no report yet: {run['status']}")
        return suggestions_for_run(self.store, run, refresh=bool(arguments.get("refresh", False)))

    def _tool_verify_candidate(self, arguments: dict[str, Any]) -> Any:
        candidate_id = _required(arguments, "candidate_id")
        return verify_candidate_by_id(self.store, candidate_id, max_tasks=int(arguments.get("max_tasks", 3)))


def _required(arguments: dict[str, Any], key: str) -> str:
    value = str(arguments.get(key) or "").strip()
    if not value:
        raise ValueError(f"missing required argument: {key}")
    return value


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def serve_stdio(store: Store, worker: RunWorker, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> None:
    """Run the JSON-RPC loop until stdin closes."""
    server = ClinicMCPServer(store, worker)
    for line in stdin:
        text = line.strip()
        if not text:
            continue
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            response: dict[str, Any] | None = _error(None, -32700, "parse error")
        else:
            response = server.handle(message) if isinstance(message, dict) else _error(None, -32600, "invalid request")
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            stdout.flush()


def main(*, db_path: str | Path | None = None, clinic_home: str | Path | None = None) -> int:
    home = Path(clinic_home).expanduser().resolve() if clinic_home else resolve_home()
    home.mkdir(parents=True, exist_ok=True)
    store = Store(resolve_db_path(home, db_path))
    serve_stdio(store, RunWorker(store, home))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
