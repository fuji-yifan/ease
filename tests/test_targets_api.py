from __future__ import annotations

import base64
import json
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


def _manifest(tmp_path: Path) -> Path:
    manifest = tmp_path / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                "id: targets-demo",
                "name: Targets Demo",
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


def _wait_for_finish(client: TestClient, run_id: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = client.get(f"/api/runs/{run_id}").json()["data"]
        if run["status"] in {"finished", "error", "cancelled"}:
            return run
        time.sleep(0.2)
    raise AssertionError(f"run did not finish: {run_id}")


def _make_client(tmp_path: Path) -> tuple[TestClient, dict]:
    manifest = _manifest(tmp_path)
    app = create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home")
    client = TestClient(app)
    project = client.post("/api/projects", json={"path": str(manifest)}).json()["data"]
    return client, project


def test_target_crud_and_validation(tmp_path: Path):
    client, project = _make_client(tmp_path)
    pid = project["id"]
    base = {"name": "live", "type": "http_json", "config": {"base_url": "http://127.0.0.1:1"}}

    created = client.post(f"/api/projects/{pid}/targets", json=base)
    assert created.status_code == 201, created.text
    live = created.json()["data"]
    assert live["lifecycle"] == "external"
    assert live["status"] == "stopped"
    assert live["config"]["base_url"] == "http://127.0.0.1:1"

    again = client.post(
        f"/api/projects/{pid}/targets",
        json={**base, "config": {"base_url": "http://127.0.0.1:2"}},
    )
    assert again.status_code == 201
    assert again.json()["data"]["id"] == live["id"]
    assert [item["name"] for item in client.get(f"/api/projects/{pid}").json()["data"]["targets"]].count("live") == 1

    patched = client.patch(
        f"/api/targets/{live['id']}",
        json={"name": "live2", "config": {"base_url": "http://127.0.0.1:3"}},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["name"] == "live2"
    assert patched.json()["data"]["config"]["base_url"] == "http://127.0.0.1:3"

    secret = client.post(
        f"/api/projects/{pid}/targets",
        json={"name": "leaky", "type": "http_openai", "config": {"base_url": "http://127.0.0.1:1", "api_key": "sk-x"}},
    )
    assert secret.status_code == 400
    assert secret.json()["error"]["code"] == "SECRET_NOT_ALLOWED"

    bad_type = client.post(
        f"/api/projects/{pid}/targets", json={"name": "x", "type": "docker", "config": {}}
    )
    assert bad_type.status_code == 400
    assert bad_type.json()["error"]["code"] == "INVALID_TARGET_TYPE"

    bad_name = client.post(
        f"/api/projects/{pid}/targets",
        json={"name": "../escape", "type": "http_openai", "config": {"base_url": "http://127.0.0.1:1"}},
    )
    assert bad_name.status_code == 400
    assert bad_name.json()["error"]["code"] == "INVALID_TARGET_NAME"

    health = client.get(f"/api/targets/{live['id']}/health").json()["data"]
    assert health["healthy"] is False
    assert health["status"] == "stopped"

    up = client.post(f"/api/targets/{live['id']}/up")
    assert up.status_code == 409
    assert up.json()["error"]["code"] == "TARGET_NOT_MANAGED"

    removed = client.delete(f"/api/targets/{live['id']}")
    assert removed.status_code == 200
    names = [item["name"] for item in client.get(f"/api/projects/{pid}").json()["data"]["targets"]]
    assert "live2" not in names


def test_managed_target_lifecycle_and_online_run(tmp_path: Path):
    (tmp_path / "server.py").write_text(SERVER_SCRIPT, encoding="utf-8")
    manifest = _manifest(tmp_path)
    original = manifest.read_text(encoding="utf-8")

    app = create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home")
    client = TestClient(app)
    project = client.post("/api/projects", json={"path": str(manifest)}).json()["data"]
    pid = project["id"]

    created = client.post(
        f"/api/projects/{pid}/targets",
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
    online = created.json()["data"]
    assert online["lifecycle"] == "managed"
    assert "api_key" not in online["config"]

    up = client.post(f"/api/targets/{online['id']}/up")
    assert up.status_code == 200, up.text
    assert up.json()["data"]["status"] == "running"
    assert up.json()["data"]["health"]["healthy"] is True

    health = client.get(f"/api/targets/{online['id']}/health").json()["data"]
    assert health["healthy"] is True
    assert health["detail"] == "managed process"

    down = client.post(f"/api/targets/{online['id']}/down")
    assert down.status_code == 200
    assert down.json()["data"]["status"] == "stopped"
    assert client.get(f"/api/targets/{online['id']}/health").json()["data"]["healthy"] is False

    taskset = tmp_path / "tasks.jsonl"
    taskset.write_text('{"id":"t1","input":"hi","expected_contains":["echo:hi"]}\n', encoding="utf-8")

    run = client.post(
        "/api/runs", json={"project_id": pid, "target": "online", "taskset": str(taskset)}
    )
    assert run.status_code == 202, run.text
    finished = _wait_for_finish(client, run.json()["data"]["id"])
    assert finished["status"] == "finished", finished
    assert finished["summary"]["passed"] == 1

    in_use = client.delete(f"/api/targets/{online['id']}")
    assert in_use.status_code == 409
    assert in_use.json()["error"]["code"] == "TARGET_IN_USE"

    assert manifest.read_text(encoding="utf-8") == original


def _jwt(payload: dict) -> str:
    def encode(value: dict) -> str:
        raw = json.dumps(value).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    return f"{encode({'alg': 'none'})}.{encode(payload)}.signature"


def _taskset(tmp_path: Path) -> Path:
    taskset = tmp_path / "tasks.jsonl"
    taskset.write_text('{"id":"t1","input":"hi","expected_contains":["echo:hi"]}\n', encoding="utf-8")
    return taskset


def test_run_preflight_rejects_unreachable_external_target(tmp_path: Path):
    client, project = _make_client(tmp_path)
    taskset = _taskset(tmp_path)

    response = client.post(
        "/api/runs",
        json={"project_id": project["id"], "target": "seed", "taskset": str(taskset)},
    )

    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "TARGET_UNREACHABLE"
    assert "请先启动该服务" in error["message"]
    assert client.get("/api/runs", params={"project_id": project["id"]}).json()["data"] == []


def test_run_preflight_rejects_missing_credentials(tmp_path: Path, monkeypatch):
    client, project = _make_client(tmp_path)
    pid = project["id"]
    created = client.post(
        f"/api/projects/{pid}/targets",
        json={
            "name": "secured",
            "type": "http_json",
            "config": {"base_url": "http://127.0.0.1:1", "api_key_env": "EASE_TEST_TOKEN"},
        },
    )
    assert created.status_code == 201, created.text
    monkeypatch.delenv("EASE_TEST_TOKEN", raising=False)

    response = client.post(
        "/api/runs",
        json={"project_id": pid, "target": "secured", "taskset": str(_taskset(tmp_path))},
    )

    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "TARGET_AUTH_MISSING"
    assert "EASE_TEST_TOKEN" in error["message"]


def test_run_preflight_rejects_expired_credentials(tmp_path: Path, monkeypatch):
    client, project = _make_client(tmp_path)
    pid = project["id"]
    created = client.post(
        f"/api/projects/{pid}/targets",
        json={
            "name": "secured",
            "type": "http_json",
            "config": {"base_url": "http://127.0.0.1:1", "api_key_env": "EASE_TEST_TOKEN"},
        },
    )
    assert created.status_code == 201, created.text
    monkeypatch.setenv("EASE_TEST_TOKEN", _jwt({"sub": "tester", "exp": 1}))

    response = client.post(
        "/api/runs",
        json={"project_id": pid, "target": "secured", "taskset": str(_taskset(tmp_path))},
    )

    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "TARGET_AUTH_EXPIRED"
    assert "EASE_TEST_TOKEN" in error["message"]
