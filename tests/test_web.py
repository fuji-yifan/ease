from __future__ import annotations

import socket
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from evolva.web.app import create_app

SERVER_SCRIPT = """
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        payload = {
            "model": "echo",
            "choices": [{"message": {"role": "assistant", "content": "echo:" + body["messages"][-1]["content"]}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        return


HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_finish(client: TestClient, run_id: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = client.get(f"/api/runs/{run_id}").json()["data"]
        if run["status"] in {"finished", "error", "cancelled"}:
            return run
        time.sleep(0.2)
    raise AssertionError(f"run did not finish: {run_id}")


def test_web_run_end_to_end(tmp_path: Path):
    (tmp_path / "server.py").write_text(SERVER_SCRIPT, encoding="utf-8")
    manifest = tmp_path / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                "id: web-demo",
                "name: Web Demo",
                f"root: {tmp_path}",
                "targets:",
                "  managed:",
                "    type: process_http",
                "    command: ['%s', 'server.py']" % sys.executable,
                "    health_path: /health",
                f"    port: {_free_port()}",
                "    startup_timeout_s: 30",
            ]
        ),
        encoding="utf-8",
    )
    taskset = tmp_path / "tasks.jsonl"
    taskset.write_text(
        '{"id":"t1","input":"hi","expected_contains":["echo:hi"]}\n'
        '{"id":"t2","input":"bye","expected_trace_events":["tool_call"]}\n',
        encoding="utf-8",
    )

    app = create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home")
    client = TestClient(app)
    preview = client.get("/api/tasksets/preview", params={"path": str(taskset)}).json()["data"]
    assert preview["count"] == 2
    assert preview["errors"] == []
    project = client.post("/api/projects", json={"path": str(manifest)}).json()["data"]
    assert project["id"] == "web-demo"
    assert [item["name"] for item in project["targets"]] == ["managed"]

    response = client.post("/api/runs", json={"project_id": "web-demo", "target": "managed", "taskset": str(taskset)})
    assert response.status_code == 202
    run_id = response.json()["data"]["id"]

    run = _wait_for_finish(client, run_id)
    assert run["status"] == "finished", run
    assert run["summary"]["passed"] == 1
    assert run["summary"]["skipped"] == 1
    assert run["summary"]["failed"] == 0

    report = client.get(f"/api/runs/{run_id}/report").json()["data"]
    assert report["target"]["kind"] == "process_http"
    assert report["tasks"]["t2"]["skipped"] is True

    events = client.get(f"/api/runs/{run_id}/events").json()["data"]
    types = [event["type"] for event in events]
    assert types[0] == "run_started"
    assert "task_done" in types
    assert types[-1] == "run_finished"
    # The UI renders live progress from these payload fields before the report exists.
    assert events[0]["payload"]["total"] == 2
    task_done_payloads = [event["payload"] for event in events if event["type"] == "task_done"]
    assert all(isinstance(payload["failed_checks"], list) for payload in task_done_payloads)

    suggestions = client.get(f"/api/runs/{run_id}/suggestions").json()["data"]
    assert suggestions and suggestions[0]["category"] == "observability"
    assert suggestions[0]["writes_back"] is False

    surfaces = client.get("/api/projects/web-demo/surfaces").json()["data"]
    assert surfaces == {"surfaces": {}, "files": []}
    escape = client.get("/api/projects/web-demo/surfaces/content", params={"path": "../escape.md"})
    assert escape.status_code == 400


def test_web_run_with_trials_reports_stability_fields(tmp_path: Path):
    (tmp_path / "server.py").write_text(SERVER_SCRIPT, encoding="utf-8")
    manifest = tmp_path / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                "id: web-trials",
                "name: Web Trials",
                f"root: {tmp_path}",
                "targets:",
                "  managed:",
                "    type: process_http",
                "    command: ['%s', 'server.py']" % sys.executable,
                "    health_path: /health",
                f"    port: {_free_port()}",
                "    startup_timeout_s: 30",
            ]
        ),
        encoding="utf-8",
    )
    taskset = tmp_path / "tasks.jsonl"
    taskset.write_text(
        '{"id":"t1","input":"hi","expected_contains":["echo:hi"]}\n'
        '{"id":"t2","input":"bye","expected_trace_events":["tool_call"]}\n',
        encoding="utf-8",
    )

    app = create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home")
    client = TestClient(app)
    project = client.post("/api/projects", json={"path": str(manifest)}).json()["data"]
    assert project["id"] == "web-trials"

    invalid = client.post(
        "/api/runs",
        json={"project_id": "web-trials", "target": "managed", "taskset": str(taskset), "trials": 4},
    )
    assert invalid.status_code == 422

    response = client.post(
        "/api/runs",
        json={"project_id": "web-trials", "target": "managed", "taskset": str(taskset), "trials": 2},
    )
    assert response.status_code == 202
    run_id = response.json()["data"]["id"]
    assert response.json()["data"]["trials"] == 2

    run = _wait_for_finish(client, run_id)
    assert run["status"] == "finished", run
    assert run["summary"]["passed"] == 1
    assert run["summary"]["flaky_tasks"] == 0
    assert run["summary"]["trial_pass_rate"] == 1.0

    report = client.get(f"/api/runs/{run_id}/report").json()["data"]
    task = report["tasks"]["t1"]
    assert len(task["trials"]) == 2
    assert task["pass_rate"] == 1.0
    assert task["flaky"] is False
    assert report["tasks"]["t2"]["skipped"] is True

    events = client.get(f"/api/runs/{run_id}/events").json()["data"]
    assert events[0]["payload"]["trials"] == 2
    done = next(event["payload"] for event in events if event["type"] == "task_done")
    assert len(done["trials"]) == 2
    assert done["pass_rate"] == 1.0


def test_web_run_generates_prompt_diff_without_writing(tmp_path: Path):
    (tmp_path / "server.py").write_text(SERVER_SCRIPT, encoding="utf-8")
    (tmp_path / "prompts").mkdir()
    prompt = tmp_path / "prompts" / "system.md"
    prompt.write_text("You are a demo agent.\n", encoding="utf-8")
    manifest = tmp_path / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                "id: diff-demo",
                "name: Diff Demo",
                f"root: {tmp_path}",
                "targets:",
                "  managed:",
                "    type: process_http",
                "    command: ['%s', 'server.py']" % sys.executable,
                "    health_path: /health",
                f"    port: {_free_port()}",
                "    startup_timeout_s: 30",
                "surfaces:",
                "  prompt:",
                "    - prompts/*.md",
            ]
        ),
        encoding="utf-8",
    )
    taskset = tmp_path / "tasks.jsonl"
    taskset.write_text('{"id":"t1","input":"hi","expected_contains":["must-include-xyz"]}\n', encoding="utf-8")

    app = create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home")
    client = TestClient(app)
    client.post("/api/projects", json={"path": str(manifest)})
    run_id = client.post(
        "/api/runs", json={"project_id": "diff-demo", "target": "managed", "taskset": str(taskset)}
    ).json()["data"]["id"]

    run = _wait_for_finish(client, run_id)
    assert run["status"] == "finished", run
    assert run["summary"]["failed"] == 1

    suggestions = client.get(f"/api/runs/{run_id}/suggestions").json()["data"]
    prompt_candidate = next(item for item in suggestions if item["category"] == "prompt")
    assert prompt_candidate["writes_back"] is False
    assert prompt_candidate["files"][0]["path"] == "prompts/system.md"
    # Guidance is abstract by default: literals stay in evidence, not the diff.
    assert "关键结论" in prompt_candidate["files"][0]["diff"]
    assert "must-include-xyz" not in prompt_candidate["files"][0]["diff"]
    assert prompt_candidate["guidance_style"] == "abstract"
    assert prompt.read_text(encoding="utf-8") == "You are a demo agent.\n"


def test_web_unknown_project_returns_envelope(tmp_path: Path):
    app = create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home")
    client = TestClient(app)
    response = client.get("/api/projects/missing")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "PROJECT_NOT_FOUND"
