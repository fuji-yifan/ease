from __future__ import annotations

import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fastapi.testclient import TestClient

from evolva.web.app import create_app

SERVER_SCRIPT = """
import json, os
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        messages = body["messages"]
        system = [m["content"] for m in messages if m.get("role") == "system"]
        answer = "echo:" + messages[-1]["content"]
        if system:
            answer += "\\n" + "\\n".join(system)
        payload = {
            "model": "echo",
            "choices": [{"message": {"role": "assistant", "content": answer}}],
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


def _project_dir(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "server.py").write_text(SERVER_SCRIPT, encoding="utf-8")
    (root / "prompts").mkdir()
    (root / "prompts" / "system.md").write_text("You are a demo agent.\n", encoding="utf-8")
    (root / "project.yaml").write_text(
        "\n".join(
            [
                "id: writeback-demo",
                "name: Writeback Demo",
                f"root: {root}",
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
        )
        + "\n",
        encoding="utf-8",
    )
    return root


class _ExternalHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        answer = str(body.get("message") or "")
        overlay = str(body.get("constraints") or "")
        if overlay:
            answer = f"{answer}\n{overlay}"
        payload = {"answer": answer}
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        return


def _external_project_dir(tmp_path: Path, base_url: str) -> Path:
    root = tmp_path / "external"
    root.mkdir()
    (root / "prompts").mkdir()
    (root / "prompts" / "system.md").write_text("You are an external demo agent.\n", encoding="utf-8")
    (root / "project.yaml").write_text(
        "\n".join(
            [
                "id: external-demo",
                "name: External Demo",
                f"root: {root}",
                "targets:",
                "  live:",
                "    type: http_json",
                f"    base_url: {base_url}",
                "    path: /chat",
                "    request:",
                "      message: '${prompt}'",
                "      constraints: '${overlay}'",
                "    response:",
                "      answer: answer",
                "surfaces:",
                "  prompt:",
                "    - prompts/*.md",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return root


def _taskset(tmp_path: Path) -> Path:
    """Seven dev tasks plus one explicit holdout, all expecting the abstract phrase."""
    path = tmp_path / "tasks.jsonl"
    rows = [{"id": f"t{i}", "input": "hi", "expected_contains": ["关键结论"]} for i in range(1, 9)]
    rows[-1]["tags"] = ["split:holdout"]
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return path


def _wait(client: TestClient, run_id: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = client.get(f"/api/runs/{run_id}").json()["data"]
        if data["status"] in {"finished", "error", "cancelled"}:
            return data
        time.sleep(0.2)
    raise AssertionError(f"run did not finish: {run_id}")


def _wait_eval(client: TestClient, change_id: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        change = client.get(f"/api/changes/{change_id}").json()["data"]
        if change["eval"].get("status") in {"completed", "error", "unsupported", "cancelled"}:
            return change
        time.sleep(0.2)
    raise AssertionError(f"eval did not finish: {change_id}")


def test_apply_and_rollback_flow(tmp_path: Path) -> None:
    project_root = _project_dir(tmp_path)
    target = project_root / "prompts" / "system.md"
    original = target.read_bytes()
    taskset = _taskset(tmp_path)

    client = TestClient(create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home"))
    project = client.post("/api/projects", json={"path": str(project_root)}).json()["data"]
    run = client.post(
        "/api/runs",
        json={"project_id": project["id"], "target": "managed", "taskset": str(taskset)},
    ).json()["data"]
    finished = _wait(client, run["id"])
    assert finished["status"] == "finished", finished

    suggestions = client.get(f"/api/runs/{run['id']}/suggestions").json()["data"]
    candidate = next(item for item in suggestions if item["category"] == "prompt")
    assert candidate["apply_supported"] is True
    assert candidate["files"][0]["before_sha256"]

    verification = client.post(f"/api/candidates/{candidate['id']}/verify").json()["data"]
    assert verification["verification"]["status"] == "verified", verification

    missing = client.post(f"/api/candidates/{candidate['id']}/apply", json={"confirm": False})
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "CONFIRMATION_REQUIRED"

    applied = client.post(f"/api/candidates/{candidate['id']}/apply", json={"confirm": True})
    assert applied.status_code == 202, applied.text
    payload = applied.json()["data"]
    change = payload["change"]
    assert change["status"] == "applied"
    assert payload["candidate"]["status"] == "applied"
    assert "<!-- ease:begin:" in target.read_text(encoding="utf-8")

    evaluated = _wait_eval(client, change["id"])
    assert evaluated["eval"]["status"] in {"completed", "error", "unsupported"}, evaluated["eval"]
    assert evaluated["files"][0]["diff"].startswith("--- a/")

    listed = client.get(f"/api/projects/{project['id']}/changes").json()["data"]
    assert [item["id"] for item in listed] == [change["id"]]
    assert "diff" not in listed[0]["files"][0]

    no_confirm = client.post(f"/api/changes/{change['id']}/rollback", json={"confirm": False})
    assert no_confirm.status_code == 400

    rolled = client.post(f"/api/changes/{change['id']}/rollback", json={"confirm": True})
    assert rolled.status_code == 200, rolled.text
    assert rolled.json()["data"]["change"]["status"] == "rolled_back"
    assert target.read_bytes() == original

    stored = client.get(f"/api/candidates/{candidate['id']}").json()["data"]
    assert stored["status"] == "verified"


def test_apply_rebases_drifted_file(tmp_path: Path) -> None:
    project_root = _project_dir(tmp_path)
    target = project_root / "prompts" / "system.md"
    taskset = _taskset(tmp_path)

    client = TestClient(create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home"))
    project = client.post("/api/projects", json={"path": str(project_root)}).json()["data"]
    run = client.post(
        "/api/runs",
        json={"project_id": project["id"], "target": "managed", "taskset": str(taskset)},
    ).json()["data"]
    _wait(client, run["id"])
    suggestions = client.get(f"/api/runs/{run['id']}/suggestions").json()["data"]
    candidate = next(item for item in suggestions if item["category"] == "prompt")
    client.post(f"/api/candidates/{candidate['id']}/verify")

    # A sibling change lands after the candidate was generated: write-back
    # rebases onto the current content instead of rejecting the suggestion.
    target.write_text("changed after verify\n", encoding="utf-8")
    response = client.post(f"/api/candidates/{candidate['id']}/apply", json={"confirm": True})
    assert response.status_code == 202, response.text
    payload = response.json()["data"]
    assert payload["change"]["status"] == "applied"
    content = target.read_text(encoding="utf-8")
    assert content.startswith("changed after verify\n")
    assert "<!-- ease:begin:" in content

    _wait_eval(client, payload["change"]["id"])
    rolled = client.post(f"/api/changes/{payload['change']['id']}/rollback", json={"confirm": True})
    assert rolled.status_code == 200, rolled.text
    assert rolled.json()["data"]["change"]["status"] == "rolled_back"
    assert target.read_text(encoding="utf-8") == "changed after verify\n"


def test_apply_requires_verified_candidate(tmp_path: Path) -> None:
    project_root = _project_dir(tmp_path)
    taskset = tmp_path / "tasks.jsonl"
    taskset.write_text('{"id":"t1","input":"hi","expected_contains":["must-include"]}\n', encoding="utf-8")

    client = TestClient(create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home"))
    project = client.post("/api/projects", json={"path": str(project_root)}).json()["data"]
    run = client.post(
        "/api/runs",
        json={"project_id": project["id"], "target": "managed", "taskset": str(taskset)},
    ).json()["data"]
    _wait(client, run["id"])
    suggestions = client.get(f"/api/runs/{run['id']}/suggestions").json()["data"]
    candidate = next(item for item in suggestions if item["category"] == "prompt")

    response = client.post(f"/api/candidates/{candidate['id']}/apply", json={"confirm": True})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "CANDIDATE_NOT_VERIFIED"


def test_external_apply_waits_for_manual_reevaluate(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ExternalHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        project_root = _external_project_dir(tmp_path, base_url)
        target = project_root / "prompts" / "system.md"
        taskset = _taskset(tmp_path)

        client = TestClient(create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home"))
        project = client.post("/api/projects", json={"path": str(project_root)}).json()["data"]
        run = client.post(
            "/api/runs",
            json={"project_id": project["id"], "target": "live", "taskset": str(taskset)},
        ).json()["data"]
        assert _wait(client, run["id"])["status"] == "finished"

        suggestions = client.get(f"/api/runs/{run['id']}/suggestions").json()["data"]
        candidate = next(item for item in suggestions if item["category"] == "prompt")
        assert candidate["apply_supported"] is True
        verification = client.post(f"/api/candidates/{candidate['id']}/verify").json()["data"]
        assert verification["verification"]["status"] == "verified", verification

        applied = client.post(f"/api/candidates/{candidate['id']}/apply", json={"confirm": True})
        assert applied.status_code == 202, applied.text
        payload = applied.json()["data"]
        assert payload["eval"]["status"] == "pending_reload"
        assert payload["change"]["eval"]["status"] == "pending_reload"
        assert payload["change"]["target_lifecycle"] == "external"
        assert "<!-- ease:begin:" in target.read_text(encoding="utf-8")

        # External targets are never auto-evaluated: the stale process would lie.
        time.sleep(0.6)
        still = client.get(f"/api/changes/{payload['change']['id']}").json()["data"]
        assert still["eval"]["status"] == "pending_reload"

        triggered = client.post(f"/api/changes/{payload['change']['id']}/evaluate")
        assert triggered.status_code == 202, triggered.text
        assert triggered.json()["data"]["eval"]["status"] == "running"

        evaluated = _wait_eval(client, payload["change"]["id"])
        assert evaluated["eval"]["status"] in {"completed", "error", "unsupported"}
        assert evaluated["eval"]["mode"] == "write_back"
    finally:
        server.shutdown()
