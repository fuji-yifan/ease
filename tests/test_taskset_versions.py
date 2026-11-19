from __future__ import annotations

import json
import socket
import sqlite3
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from evolva.eval.goals import GateConfig, write_gate
from evolva.web.app import create_app
from evolva.web.store import Store
from evolva.web.worker import RunWorker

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


def _project(root: Path, project_id: str = "version-demo") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                f"id: {project_id}",
                "name: Version Demo",
                f"root: {root}",
                "targets:",
                "  seed:",
                "    type: http_openai",
                "    base_url: http://127.0.0.1:1/v1",
                "    model: echo",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return manifest


def _setup(tmp_path: Path, project_id: str = "version-demo") -> tuple[TestClient, dict]:
    manifest = _project(tmp_path / "project", project_id)
    client = TestClient(create_app(db_path=tmp_path / "state.db", clinic_home=tmp_path / "home"))
    created = client.post("/api/projects", json={"path": str(manifest)})
    assert created.status_code == 201, created.text
    return client, created.json()["data"]


def _taskset_dir(tmp_path: Path, project: dict) -> Path:
    root = tmp_path / "home" / "projects" / project["id"] / "tasksets"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _jsonl(*rows: dict) -> str:
    return "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"


def _task(task_id: str, text: str = "hi", **extra) -> dict:
    return {"id": task_id, "input": text, **extra}


def _save(client: TestClient, project_id: str, name: str, content: str, *, overwrite: bool = False):
    return client.post(
        f"/api/projects/{project_id}/tasksets/save",
        json={"name": name, "content": content, "overwrite": overwrite},
    )


def _managed_project(tmp_path: Path) -> tuple[TestClient, dict, str]:
    (tmp_path / "project").mkdir(parents=True, exist_ok=True)
    (tmp_path / "project" / "server.py").write_text(SERVER_SCRIPT, encoding="utf-8")
    client, project = _setup(tmp_path)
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


def _wait_for_finish(client: TestClient, run_id: str) -> dict:
    deadline = time.time() + 60
    while time.time() < deadline:
        run = client.get(f"/api/runs/{run_id}").json()["data"]
        if run["status"] in {"finished", "error", "cancelled"}:
            return run
        time.sleep(0.2)
    raise AssertionError(f"run did not finish: {run_id}")


# --- store -----------------------------------------------------------------


def test_record_version_deduplicates_same_content(tmp_path: Path) -> None:
    store = Store(tmp_path / "state.db")
    first, created = store.record_taskset_version(
        project_id="p1", taskset_name="alpha.jsonl", content="a\n", content_hash="h1", task_count=1
    )
    second, created_again = store.record_taskset_version(
        project_id="p1", taskset_name="alpha.jsonl", content="a\n", content_hash="h1", task_count=1
    )
    assert created is True and created_again is False
    assert first["id"] == second["id"]
    assert first["version"] == 1


def test_record_version_increments_per_name(tmp_path: Path) -> None:
    store = Store(tmp_path / "state.db")
    one, _ = store.record_taskset_version(
        project_id="p1", taskset_name="alpha.jsonl", content="a\n", content_hash="h1", task_count=1
    )
    two, _ = store.record_taskset_version(
        project_id="p1", taskset_name="alpha.jsonl", content="b\n", content_hash="h2", task_count=1
    )
    other, _ = store.record_taskset_version(
        project_id="p1", taskset_name="beta.jsonl", content="a\n", content_hash="h1", task_count=1
    )
    assert (one["version"], two["version"], other["version"]) == (1, 2, 1)
    versions = store.list_taskset_versions(project_id="p1", taskset_name="alpha.jsonl")
    assert [item["version"] for item in versions] == [2, 1]
    assert "content" not in versions[0]


def test_store_migrates_legacy_run_table(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE run (
          id TEXT PRIMARY KEY,
          project_id TEXT NOT NULL,
          target_id TEXT NOT NULL,
          taskset_path TEXT NOT NULL,
          status TEXT NOT NULL,
          report_path TEXT NOT NULL DEFAULT '',
          summary_json TEXT NOT NULL DEFAULT '{}',
          error TEXT NOT NULL DEFAULT '',
          created_at TEXT NOT NULL,
          started_at TEXT,
          ended_at TEXT
        );
        INSERT INTO run (id, project_id, target_id, taskset_path, status, created_at)
        VALUES ('run_old', 'p1', 't1', '/tmp/home/alpha.jsonl', 'finished', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    store = Store(db)
    run = store.get_run("run_old")
    assert run is not None
    assert run["taskset_name"] == "alpha.jsonl"
    assert run["taskset_version_id"] == ""
    assert run["taskset_hash"] == ""
    assert run["gate_config"] is None


def test_rename_taskset_versions_merges_and_renumbers(tmp_path: Path) -> None:
    store = Store(tmp_path / "state.db")
    a1, _ = store.record_taskset_version(
        project_id="p1", taskset_name="a.jsonl", content="one\n", content_hash="h1", task_count=1
    )
    store.record_taskset_version(
        project_id="p1", taskset_name="a.jsonl", content="two\n", content_hash="h2", task_count=1
    )
    b1, _ = store.record_taskset_version(
        project_id="p1", taskset_name="b.jsonl", content="one\n", content_hash="h1", task_count=1
    )
    run = store.create_run(
        project_id="p1",
        target_id="t1",
        taskset_path="/tmp/a.jsonl",
        taskset_version_id=a1["id"],
        taskset_name="a.jsonl",
    )

    stats = store.rename_taskset_versions(project_id="p1", old_name="a.jsonl", new_name="b.jsonl")

    assert stats["merged"] == 1
    assert stats["moved"] == 1
    versions = store.list_taskset_versions(project_id="p1", taskset_name="b.jsonl")
    assert [item["version"] for item in versions] == [2, 1]
    assert {item["content_hash"] for item in versions} == {"h1", "h2"}
    assert store.list_taskset_versions(project_id="p1", taskset_name="a.jsonl") == []
    assert store.get_run(run["id"])["taskset_version_id"] == b1["id"]


# --- save / listing --------------------------------------------------------


def test_save_records_version_and_is_idempotent(tmp_path: Path) -> None:
    client, project = _setup(tmp_path)
    content = _jsonl(_task("t1"))

    first = _save(client, project["id"], "alpha.jsonl", content)
    assert first.status_code == 200, first.text
    data = first.json()["data"]
    assert data["version"] == 1 and data["version_created"] is True

    again = _save(client, project["id"], "alpha.jsonl", content, overwrite=True).json()["data"]
    assert again["version_id"] == data["version_id"]
    assert again["version_created"] is False

    changed = _save(client, project["id"], "alpha.jsonl", _jsonl(_task("t1"), _task("t2")), overwrite=True)
    changed_data = changed.json()["data"]
    assert changed_data["version"] == 2
    assert changed_data["version_created"] is True


def test_versions_listing_file_states(tmp_path: Path) -> None:
    client, project = _setup(tmp_path)
    pid = project["id"]
    root = _taskset_dir(tmp_path, project)
    (root / "raw.jsonl").write_text(_jsonl(_task("t1")), encoding="utf-8")

    untracked = client.get(f"/api/projects/{pid}/tasksets/raw.jsonl/versions").json()["data"]
    assert untracked["file_state"] == "untracked"
    assert untracked["version_count"] == 0

    _save(client, pid, "alpha.jsonl", _jsonl(_task("t1")))
    clean = client.get(f"/api/projects/{pid}/tasksets/alpha.jsonl/versions").json()["data"]
    assert clean["file_state"] == "clean"
    assert clean["version_count"] == 1
    assert clean["versions"][0]["is_current"] is True
    assert clean["current_version_id"] == clean["latest_version_id"]

    (root / "alpha.jsonl").write_text(_jsonl(_task("t1"), _task("t2")), encoding="utf-8")
    modified = client.get(f"/api/projects/{pid}/tasksets/alpha.jsonl/versions").json()["data"]
    assert modified["file_state"] == "modified"
    assert modified["current_version_id"] == ""

    (root / "alpha.jsonl").unlink()
    missing = client.get(f"/api/projects/{pid}/tasksets/alpha.jsonl/versions").json()["data"]
    assert missing["file_state"] == "missing"
    assert missing["version_count"] == 1


def test_delete_keeps_versions_and_snapshot(tmp_path: Path) -> None:
    client, project = _setup(tmp_path)
    pid = project["id"]
    _save(client, pid, "alpha.jsonl", _jsonl(_task("t1")))

    deleted = client.delete(f"/api/projects/{pid}/tasksets/alpha.jsonl")
    assert deleted.status_code == 200
    assert deleted.json()["data"]["versions_kept"] == 1

    listing = client.get(f"/api/projects/{pid}/tasksets/alpha.jsonl/versions").json()["data"]
    assert listing["version_count"] == 1
    version_id = listing["versions"][0]["id"]
    detail = client.get(f"/api/projects/{pid}/tasksets/alpha.jsonl/versions/{version_id}").json()["data"]
    assert detail["tasks"] == [_task("t1")]

    other_project, created = _setup(tmp_path / "other", project_id="version-other")
    assert created["id"] != pid
    crossed = other_project.get(
        f"/api/projects/{created['id']}/tasksets/alpha.jsonl/versions/{version_id}"
    )
    assert crossed.status_code == 404
    assert crossed.json()["error"]["code"] == "VERSION_NOT_FOUND"


# --- compare ---------------------------------------------------------------


def test_compare_reports_added_removed_changed(tmp_path: Path) -> None:
    client, project = _setup(tmp_path)
    pid = project["id"]
    first = _save(
        client, pid, "alpha.jsonl", _jsonl(_task("t1"), _task("t2", "old"), _task("t3"))
    ).json()["data"]["version_id"]
    second = _save(
        client,
        pid,
        "alpha.jsonl",
        _jsonl(_task("t1"), _task("t2", "new"), _task("t4")),
        overwrite=True,
    ).json()["data"]["version_id"]

    compared = client.get(
        f"/api/projects/{pid}/tasksets/alpha.jsonl/versions/compare",
        params={"from": first, "to": second},
    )
    assert compared.status_code == 200, compared.text
    data = compared.json()["data"]
    assert data["summary"] == {
        "added": 1,
        "removed": 1,
        "changed": 1,
        "unchanged": 1,
        "from_total": 3,
        "to_total": 3,
    }
    by_id = {item["id"]: item for item in data["tasks"]}
    assert by_id["t1"]["status"] == "unchanged"
    assert by_id["t2"]["status"] == "changed"
    assert by_id["t2"]["changed_fields"] == ["input"]
    assert by_id["t2"]["diff"].startswith("--- from")
    assert by_id["t4"]["status"] == "added"
    assert by_id["t3"]["status"] == "removed"
    assert data["from"]["label"] == "v1"
    assert data["to"]["label"] == "v2"


def test_compare_to_current_reads_live_file(tmp_path: Path) -> None:
    client, project = _setup(tmp_path)
    pid = project["id"]
    version_id = _save(client, pid, "alpha.jsonl", _jsonl(_task("t1"))).json()["data"]["version_id"]
    root = _taskset_dir(tmp_path, project)
    (root / "alpha.jsonl").write_text(_jsonl(_task("t1"), _task("t2")), encoding="utf-8")

    data = client.get(
        f"/api/projects/{pid}/tasksets/alpha.jsonl/versions/compare",
        params={"from": version_id, "to": "current"},
    ).json()["data"]
    assert data["to"]["label"] == "当前文件"
    assert data["summary"]["added"] == 1

    (root / "alpha.jsonl").unlink()
    missing = client.get(
        f"/api/projects/{pid}/tasksets/alpha.jsonl/versions/compare",
        params={"from": version_id, "to": "current"},
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "TASKSET_NOT_FOUND"


def test_compare_duplicate_ids_warns(tmp_path: Path) -> None:
    client, project = _setup(tmp_path)
    pid = project["id"]
    first = _save(client, pid, "alpha.jsonl", _jsonl(_task("dup", "a"))).json()["data"]["version_id"]
    second = _save(
        client, pid, "alpha.jsonl", _jsonl(_task("dup", "a"), _task("dup", "b")), overwrite=True
    ).json()["data"]["version_id"]

    data = client.get(
        f"/api/projects/{pid}/tasksets/alpha.jsonl/versions/compare",
        params={"from": first, "to": second},
    ).json()["data"]
    assert data["duplicate_ids"] == ["dup"]
    assert data["summary"]["changed"] == 1


# --- run pinning -----------------------------------------------------------


def test_create_run_binds_version_and_reports_snapshot(tmp_path: Path) -> None:
    client, project, target = _managed_project(tmp_path)
    root = _taskset_dir(tmp_path, project)
    taskset = root / "alpha.jsonl"
    taskset.write_text(_jsonl(_task("t1", "hi", expected_contains=["echo:hi"])), encoding="utf-8")

    response = client.post(
        "/api/runs", json={"project_id": project["id"], "target": target, "taskset": str(taskset)}
    )
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["taskset_name"] == "alpha.jsonl"
    assert data["taskset_version"] == 1
    assert data["taskset_version_id"]
    assert len(data["taskset_hash"]) == 64
    assert data["gate_config"] == {"gate": None, "error": ""}
    assert data["taskset_version_info"]["version"] == 1

    run = _wait_for_finish(client, data["id"])
    assert run["status"] == "finished"
    report = json.loads(Path(run["report_path"]).read_text(encoding="utf-8"))
    assert report["taskset"]["version_id"] == data["taskset_version_id"]
    assert report["name"] == "alpha"


def test_create_run_rejects_invalid_content(tmp_path: Path) -> None:
    client, project = _setup(tmp_path)
    root = _taskset_dir(tmp_path, project)
    bad_bytes = root / "binary.jsonl"
    bad_bytes.write_bytes(b"\xff\xfe\x00\x01")
    broken = root / "broken.jsonl"
    broken.write_text("{not json}\n", encoding="utf-8")
    empty = root / "empty.jsonl"
    empty.write_text("\n# comment only\n", encoding="utf-8")

    for path in (bad_bytes, broken, empty):
        response = client.post(
            "/api/runs",
            json={"project_id": project["id"], "target": "seed", "taskset": str(path)},
        )
        assert response.status_code == 400, (path, response.text)


def test_run_pins_content_when_file_edited_before_worker(tmp_path: Path, monkeypatch) -> None:
    client, project, target = _managed_project(tmp_path)
    worker = client.app.state.worker
    monkeypatch.setattr(worker, "start", lambda run_id: None)
    root = _taskset_dir(tmp_path, project)
    taskset = root / "alpha.jsonl"
    taskset.write_text(_jsonl(_task("t1", "hi", expected_contains=["echo:hi"])), encoding="utf-8")

    created = client.post(
        "/api/runs", json={"project_id": project["id"], "target": target, "taskset": str(taskset)}
    ).json()["data"]

    taskset.write_text(_jsonl(_task("t2", "bye", expected_contains=["echo:bye"])), encoding="utf-8")
    worker._execute(created["id"])
    run = client.get(f"/api/runs/{created['id']}").json()["data"]
    assert run["status"] == "finished", run
    report = json.loads(Path(run["report_path"]).read_text(encoding="utf-8"))
    assert "t1" in report["tasks"] and "t2" not in report["tasks"]


def test_run_uses_pinned_gate_after_sidecar_change(tmp_path: Path, monkeypatch) -> None:
    client, project, target = _managed_project(tmp_path)
    worker = client.app.state.worker
    monkeypatch.setattr(worker, "start", lambda run_id: None)
    root = _taskset_dir(tmp_path, project)
    taskset = root / "alpha.jsonl"
    taskset.write_text(_jsonl(_task("t1", "hi", expected_contains=["echo:hi"])), encoding="utf-8")
    write_gate(taskset, GateConfig(min_pass_rate=1.0))

    created = client.post(
        "/api/runs", json={"project_id": project["id"], "target": target, "taskset": str(taskset)}
    ).json()["data"]
    assert created["gate_config"]["gate"]["min_pass_rate"] == 1.0

    # A gate added after run creation must not affect the pinned run.
    write_gate(taskset, GateConfig(min_pass_rate=1.0, tags=["missing-tag"]))
    worker._execute(created["id"])
    run = client.get(f"/api/runs/{created['id']}").json()["data"]
    assert run["status"] == "finished", run
    assert run["gate"]["ok"] is True


def test_worker_legacy_run_falls_back_to_path(tmp_path: Path) -> None:
    client, project, target = _managed_project(tmp_path)
    store = client.app.state.store
    worker = client.app.state.worker
    root = _taskset_dir(tmp_path, project)
    taskset = root / "alpha.jsonl"
    taskset.write_text(_jsonl(_task("t1", "hi", expected_contains=["echo:hi"])), encoding="utf-8")

    target_row = next(
        item
        for item in client.get(f"/api/projects/{project['id']}").json()["data"]["targets"]
        if item["name"] == target
    )
    run = store.create_run(
        project_id=project["id"], target_id=target_row["id"], taskset_path=str(taskset)
    )
    worker._execute(run["id"])
    finished = store.get_run(run["id"])
    assert finished["status"] == "finished", finished


def test_worker_pinned_run_missing_version_fails(tmp_path: Path) -> None:
    client, project, target = _managed_project(tmp_path)
    store = client.app.state.store
    worker = client.app.state.worker
    target_row = next(item for item in client.get(f"/api/projects/{project['id']}").json()["data"]["targets"] if item["name"] == target)
    run = store.create_run(
        project_id=project["id"],
        target_id=target_row["id"],
        taskset_path=str(_taskset_dir(tmp_path, project) / "gone.jsonl"),
        taskset_version_id="tv_missing",
        taskset_name="gone.jsonl",
    )
    worker._execute(run["id"])
    failed = store.get_run(run["id"])
    assert failed["status"] == "error"
    assert "snapshot missing" in failed["error"]


def test_rerun_pinned_version_after_file_delete(tmp_path: Path) -> None:
    client, project, target = _managed_project(tmp_path)
    root = _taskset_dir(tmp_path, project)
    taskset = root / "alpha.jsonl"
    taskset.write_text(_jsonl(_task("t1", "hi", expected_contains=["echo:hi"])), encoding="utf-8")
    first = client.post(
        "/api/runs", json={"project_id": project["id"], "target": target, "taskset": str(taskset)}
    ).json()["data"]
    _wait_for_finish(client, first["id"])
    client.delete(f"/api/projects/{project['id']}/tasksets/alpha.jsonl")
    assert not taskset.exists()

    rerun = client.post(
        "/api/runs",
        json={"project_id": project["id"], "target": target, "taskset_version_id": first["taskset_version_id"]},
    )
    assert rerun.status_code == 202, rerun.text
    finished = _wait_for_finish(client, rerun.json()["data"]["id"])
    assert finished["status"] == "finished", finished
    assert finished["taskset_version_id"] == first["taskset_version_id"]


def test_rename_moves_versions_and_keeps_run_binding(tmp_path: Path) -> None:
    client, project, target = _managed_project(tmp_path)
    root = _taskset_dir(tmp_path, project)
    taskset = root / "alpha.jsonl"
    taskset.write_text(_jsonl(_task("t1", "hi", expected_contains=["echo:hi"])), encoding="utf-8")
    run = client.post(
        "/api/runs", json={"project_id": project["id"], "target": target, "taskset": str(taskset)}
    ).json()["data"]
    _wait_for_finish(client, run["id"])

    renamed = client.patch(
        f"/api/projects/{project['id']}/tasksets/alpha.jsonl", json={"new_name": "beta.jsonl"}
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["data"]["versions"]["moved"] == 1

    listing = client.get(f"/api/projects/{project['id']}/tasksets/beta.jsonl/versions").json()["data"]
    assert listing["version_count"] == 1
    detail = client.get(f"/api/runs/{run['id']}").json()["data"]
    assert detail["taskset_name"] == "beta.jsonl"
    assert detail["taskset_version_id"] == run["taskset_version_id"]


# --- baseline --------------------------------------------------------------


def test_baseline_prefers_same_name_across_versions(tmp_path: Path) -> None:
    store = Store(tmp_path / "state.db")
    worker = RunWorker(store, tmp_path / "home")
    old_report = tmp_path / "old.json"
    old_report.write_text("{}", encoding="utf-8")
    old = store.create_run(
        project_id="p1",
        target_id="t1",
        taskset_path=str(tmp_path / "elsewhere" / "alpha.jsonl"),
        taskset_name="alpha.jsonl",
        taskset_version_id="tv_old",
        taskset_version=1,
    )
    store.update_run(old["id"], status="finished", report_path=str(old_report))
    new = store.create_run(
        project_id="p1",
        target_id="t1",
        taskset_path=str(tmp_path / "alpha.jsonl"),
        taskset_name="alpha.jsonl",
        taskset_version_id="tv_new",
        taskset_version=2,
    )

    resolved = worker._resolve_baseline(new, GateConfig(no_regression=True))
    assert resolved == old_report


def test_baseline_falls_back_to_path_and_explicit_wins(tmp_path: Path) -> None:
    store = Store(tmp_path / "state.db")
    worker = RunWorker(store, tmp_path / "home")
    taskset = tmp_path / "alpha.jsonl"
    old_report = tmp_path / "old.json"
    old_report.write_text("{}", encoding="utf-8")
    old = store.create_run(project_id="p1", target_id="t1", taskset_path=str(taskset))
    store.update_run(old["id"], status="finished", report_path=str(old_report))
    with store._connect() as conn:
        conn.execute("UPDATE run SET taskset_name = '' WHERE id = ?", (old["id"],))
    new = store.create_run(project_id="p1", target_id="t1", taskset_path=str(taskset), taskset_name="alpha.jsonl")

    assert worker._resolve_baseline(new, GateConfig(no_regression=True)) == old_report
    explicit = worker._resolve_baseline(
        new, GateConfig(no_regression=True, baseline="custom.json")
    )
    assert explicit == tmp_path / "custom.json"
