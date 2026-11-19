from __future__ import annotations

import json
import socket
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from evolva.eval.goals import meta_path, write_gate, GateConfig
from evolva.web.app import create_app

SERVER_SCRIPT = """
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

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


def _manifest(tmp_path: Path) -> Path:
    manifest = tmp_path / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                "id: gate-demo",
                "name: Gate Demo",
                f"root: {tmp_path}",
                "targets:",
                "  seed:",
                "    type: http_openai",
                "    base_url: http://127.0.0.1:1/v1",
                "    model: echo",
            ]
        ),
        encoding="utf-8",
    )
    return manifest


def _make_client(tmp_path: Path) -> tuple[TestClient, dict]:
    manifest = _manifest(tmp_path)
    app = create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home")
    client = TestClient(app)
    project = client.post("/api/projects", json={"path": str(manifest)}).json()["data"]
    return client, project


def _taskset(tmp_path: Path, project: dict) -> Path:
    root = tmp_path / "home" / "projects" / project["id"] / "tasksets"
    root.mkdir(parents=True, exist_ok=True)
    path = root / "alpha.jsonl"
    path.write_text('{"id":"t1","input":"hi","expected_contains":["echo:hi"]}\n', encoding="utf-8")
    return path


def test_taskset_gate_get_put_delete_and_listing(tmp_path: Path):
    client, project = _make_client(tmp_path)
    pid = project["id"]
    _taskset(tmp_path, project)

    got = client.get(f"/api/projects/{pid}/tasksets/alpha.jsonl/gate")
    assert got.status_code == 200, got.text
    assert got.json()["data"]["gate"] is None
    assert got.json()["data"]["defaults"]["risk_veto"] is True

    put = client.put(
        f"/api/projects/{pid}/tasksets/alpha.jsonl/gate",
        json={"min_pass_rate": 0.9, "tags": ["regression"], "tag_mode": "all", "risk_veto": False},
    )
    assert put.status_code == 200, put.text
    gate = put.json()["data"]["gate"]
    assert gate["min_pass_rate"] == 0.9
    assert gate["tags"] == ["regression"]
    assert gate["tag_mode"] == "all"
    assert gate["risk_veto"] is False

    listing = client.get(f"/api/projects/{pid}/tasksets").json()["data"]["tasksets"]
    entry = next(item for item in listing if item["name"] == "alpha.jsonl")
    assert entry["gate"]["min_pass_rate"] == 0.9
    assert len([item for item in listing if item["name"].endswith(".jsonl")]) == 1

    deleted = client.delete(f"/api/projects/{pid}/tasksets/alpha.jsonl/gate")
    assert deleted.status_code == 200
    assert deleted.json()["data"]["deleted"] is True
    assert client.get(f"/api/projects/{pid}/tasksets/alpha.jsonl/gate").json()["data"]["gate"] is None


def test_taskset_gate_validation_and_missing(tmp_path: Path):
    client, project = _make_client(tmp_path)
    pid = project["id"]
    _taskset(tmp_path, project)

    invalid = client.put(
        f"/api/projects/{pid}/tasksets/alpha.jsonl/gate",
        json={"min_pass_rate": 2},
    )
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "INVALID_GATE"

    missing = client.get(f"/api/projects/{pid}/tasksets/nope.jsonl/gate")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "TASKSET_NOT_FOUND"


def test_rename_moves_and_delete_removes_gate_sidecar(tmp_path: Path):
    client, project = _make_client(tmp_path)
    pid = project["id"]
    path = _taskset(tmp_path, project)
    write_gate(path, GateConfig(min_pass_rate=0.8))

    renamed = client.patch(
        f"/api/projects/{pid}/tasksets/alpha.jsonl",
        json={"new_name": "beta.jsonl"},
    )
    assert renamed.status_code == 200, renamed.text
    assert not meta_path(path).exists()
    new_path = path.with_name("beta.jsonl")
    assert meta_path(new_path).exists()
    assert client.get(f"/api/projects/{pid}/tasksets/beta.jsonl/gate").json()["data"]["gate"]["min_pass_rate"] == 0.8

    removed = client.delete(f"/api/projects/{pid}/tasksets/beta.jsonl")
    assert removed.status_code == 200
    assert not meta_path(new_path).exists()


def test_invalid_gate_sidecar_returns_400(tmp_path: Path):
    client, project = _make_client(tmp_path)
    pid = project["id"]
    path = _taskset(tmp_path, project)
    meta_path(path).write_text("{broken", encoding="utf-8")

    response = client.get(f"/api/projects/{pid}/tasksets/alpha.jsonl/gate")

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_GATE"


def _wait_for_finish(client: TestClient, run_id: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = client.get(f"/api/runs/{run_id}").json()["data"]
        if run["status"] in {"finished", "error", "cancelled"}:
            return run
        time.sleep(0.2)
    raise AssertionError(f"run did not finish: {run_id}")


def _managed_project(tmp_path: Path) -> tuple[TestClient, dict, str]:
    (tmp_path / "server.py").write_text(SERVER_SCRIPT, encoding="utf-8")
    client, project = _make_client(tmp_path)
    created = client.post(
        f"/api/projects/{project['id']}/targets",
        json={
            "name": "online",
            "type": "process_http",
            "config": {
                "command": [sys.executable, "server.py"],
                "health_path": "/health",
                "port": _free_port(),
                "startup_timeout_s": 30,
            },
        },
    )
    assert created.status_code == 201, created.text
    return client, project, "online"


def _run(client: TestClient, project: dict, target: str, taskset: Path) -> dict:
    response = client.post(
        "/api/runs",
        json={"project_id": project["id"], "target": target, "taskset": str(taskset)},
    )
    assert response.status_code == 202, response.text
    return _wait_for_finish(client, response.json()["data"]["id"])


def test_worker_attaches_gate_to_report_and_run(tmp_path: Path):
    client, project, target = _managed_project(tmp_path)
    taskset = _taskset(tmp_path, project)
    write_gate(taskset, GateConfig(min_pass_rate=1.0, tags=[]))

    run = _run(client, project, target, taskset)

    assert run["status"] == "finished", run
    assert run["gate"]["ok"] is True
    assert run["gate"]["pass_rate"] == 1.0
    assert run["summary"]["pass_rate"] == 1.0
    assert run["summary"]["scored"] == 1

    report = json.loads(Path(run["report_path"]).read_text(encoding="utf-8"))
    assert report["gate"]["ok"] is True
    assert report["tasks"]["t1"]["tags"] == []


def test_gate_failure_keeps_run_finished_and_suggestions_work(tmp_path: Path):
    client, project, target = _managed_project(tmp_path)
    root = tmp_path / "home" / "projects" / project["id"] / "tasksets"
    root.mkdir(parents=True, exist_ok=True)
    taskset = root / "failing.jsonl"
    taskset.write_text('{"id":"t1","input":"hi","expected_contains":["impossible"]}\n', encoding="utf-8")
    write_gate(taskset, GateConfig(min_pass_rate=1.0))

    run = _run(client, project, target, taskset)

    assert run["status"] == "finished", run
    assert run["gate"]["ok"] is False
    assert any("pass_rate" in item for item in run["gate"]["regressions"])
    report = json.loads(Path(run["report_path"]).read_text(encoding="utf-8"))
    assert report["tasks"]["t1"]["passed"] is False


def test_worker_without_sidecar_emits_empty_gate(tmp_path: Path):
    client, project, target = _managed_project(tmp_path)
    taskset = _taskset(tmp_path, project)

    run = _run(client, project, target, taskset)

    assert run["status"] == "finished"
    assert run["gate"] == {}
    report = json.loads(Path(run["report_path"]).read_text(encoding="utf-8"))
    assert "gate" not in report


def test_attribution_endpoint_new_and_legacy_reports(tmp_path: Path):
    client, project, target = _managed_project(tmp_path)
    root = tmp_path / "home" / "projects" / project["id"] / "tasksets"
    root.mkdir(parents=True, exist_ok=True)
    taskset = root / "failing.jsonl"
    taskset.write_text('{"id":"t1","input":"hi","expected_contains":["impossible"]}\n', encoding="utf-8")

    run = _run(client, project, target, taskset)
    attribution = client.get(f"/api/runs/{run['id']}/attribution").json()["data"]

    assert attribution["summary"]["total"] == 1
    assert attribution["summary"]["failed"] == 1
    assert attribution["tasks"]["t1"]["category"] == "model"

    report_path = Path(run["report_path"])
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report.pop("attribution", None)
    report["tasks"]["t1"].pop("attribution", None)
    report_path.write_text(json.dumps(report), encoding="utf-8")

    backfilled = client.get(f"/api/runs/{run['id']}/attribution").json()["data"]
    assert backfilled["tasks"]["t1"]["category"] == "model"


def test_invalid_sidecar_fails_closed(tmp_path: Path):
    client, project, target = _managed_project(tmp_path)
    taskset = _taskset(tmp_path, project)
    meta_path(taskset).write_text("{broken", encoding="utf-8")

    run = _run(client, project, target, taskset)

    assert run["status"] == "finished"
    assert run["gate"]["ok"] is False
    assert run["gate"]["regressions"]
