from __future__ import annotations

import io
import json
import socket
import sqlite3
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from evolva.connectors.base import Capabilities, RunRequest, TargetAdapter, Trajectory
from evolva.project.evidence import build_evidence_bundle
from evolva.project.manifest import ProjectSpec
from evolva.project.outbox import export_candidate
from evolva.project.verifier import PromptOverlayTarget, verify_candidate
from evolva.web.app import create_app
from evolva.web.mcp_server import ClinicMCPServer, serve_stdio
from evolva.web.service import experience_ablation
from evolva.web.store import Store
from evolva.web.worker import RunWorker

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


def _project(tmp_path: Path) -> ProjectSpec:
    (tmp_path / "server.py").write_text(SERVER_SCRIPT, encoding="utf-8")
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "system.md").write_text("You are a demo agent.\n", encoding="utf-8")
    manifest = tmp_path / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                "id: m4-demo",
                "name: M4 Demo",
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
    return ProjectSpec.from_file(manifest)


def _taskset(tmp_path: Path) -> Path:
    """Seven dev tasks plus one explicit holdout, all expecting the abstract phrase.

    The echo server mirrors system messages into the answer, so the shadow
    overlay makes dev/holdout tasks pass while earlier runs fail.
    """
    path = tmp_path / "tasks.jsonl"
    rows = [{"id": f"t{i}", "input": "hi", "expected_contains": ["关键结论"]} for i in range(1, 9)]
    rows[-1]["tags"] = ["split:holdout"]
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return path


def _report() -> dict:
    return {
        "version": 1,
        "name": "tasks",
        "target": {"kind": "process_http", "lifecycle": "managed", "protocol": "openai_chat", "version": "", "caps": ["run"]},
        "target_name": "managed",
        "summary": {"total": 2, "passed": 1, "failed": 1, "skipped": 1},
        "tasks": {
            "t1": {
                "passed": False,
                "score": 0.0,
                "skipped": False,
                "duration_ms": 10,
                "metrics": {},
                "score_report": {
                    "checks": [
                        {"name": "contains:must-include", "passed": False, "dimension": "correctness", "expected": "must-include"}
                    ]
                },
            },
            "t2": {"passed": True, "score": 1.0, "skipped": False, "duration_ms": 10, "score_report": {"checks": []}},
            "t3": {"passed": False, "score": 0.0, "skipped": True, "skip_reason": "target has no trace capability", "score_report": {"checks": []}},
        },
    }


def _candidate() -> dict:
    return {
        "id": "cand_test123",
        "title": "补齐失败任务的应答内容",
        "category": "prompt",
        "rationale": "1 条断言未通过",
        "confidence": 0.68,
        "risk": "low",
        "evidence": [{"task": "t1", "check": "contains:must-include", "expected": "must-include"}],
        "guidance": "- 回复必须显式包含：`must-include`",
        "files": [{"path": "prompts/system.md", "diff": "--- a/prompts/system.md\n+++ b/prompts/system.md\n+must-include\n"}],
        "writes_back": False,
    }


def test_evidence_bundle_normalizes_report():
    bundle = build_evidence_bundle(_report(), run_id="run_1", project_id="m4-demo")
    assert [item.task_id for item in bundle.failed_tasks()] == ["t1"]
    assert [item.task_id for item in bundle.skipped_tasks()] == ["t3"]
    assert [item.task_id for item in bundle.passed_tasks()] == ["t2"]
    assert {item.category for item in bundle.items} == {"correctness", "capability"}
    dream = bundle.dream_evidence()
    assert set(dream[0]) >= {"id", "source", "category", "summary", "refs", "weight"}
    assert bundle.to_dict()["summary"]["failed"] == 1


class _CaptureTarget(TargetAdapter):
    kind = "fake"

    def __init__(self):
        self.requests: list[RunRequest] = []

    def capabilities(self) -> Capabilities:
        return Capabilities()

    def run(self, request: RunRequest) -> Trajectory:
        self.requests.append(request)
        return Trajectory(answer="ok")


def test_prompt_overlay_injects_system_message_once():
    inner = _CaptureTarget()
    target = PromptOverlayTarget(inner, "always answer in JSON")
    target.run(RunRequest(task_id="t1", messages=[{"role": "user", "content": "hi"}]))
    target.run(RunRequest(task_id="t2", messages=[{"role": "system", "content": "base"}, {"role": "user", "content": "hi"}]))
    first = inner.requests[0].messages
    second = inner.requests[1].messages
    assert first[0]["role"] == "system" and "always answer in JSON" in first[0]["content"]
    assert second[0]["role"] == "system" and "always answer in JSON" in second[0]["content"]
    assert len(second) == 3


def test_verify_candidate_shadow_reruns_without_writing(tmp_path: Path):
    spec = _project(tmp_path)
    original = (tmp_path / "prompts" / "system.md").read_text(encoding="utf-8")
    result = verify_candidate(
        _candidate(),
        _report(),
        spec,
        [{"id": "t1", "input": "hi", "expected_contains": ["must-include"]}],
        target_name="managed",
    )
    # One task means no holdout group: improvement cannot be verified, only weak.
    assert result["status"] == "weak", result
    assert result["ok"] is False
    assert result["holdout_missing"] is True
    assert result["tasks"][0]["task_id"] == "t1"
    assert result["before_avg"] == 0.0 and result["after_avg"] == 1.0
    assert "must-include" in result["overlay"]
    assert (tmp_path / "prompts" / "system.md").read_text(encoding="utf-8") == original


def test_export_candidate_writes_outbox_only(tmp_path: Path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "prompts").mkdir()
    (project_dir / "prompts" / "system.md").write_text("original\n", encoding="utf-8")
    result = export_candidate(_candidate(), clinic_home=tmp_path / "home", project_id="m4-demo")
    assert result["has_diff"] is True
    assert result["writes_back"] is False
    assert Path(result["diff_path"]).read_text(encoding="utf-8").startswith("--- a/prompts/system.md")
    assert Path(result["preview_path"]).exists()
    assert (project_dir / "prompts" / "system.md").read_text(encoding="utf-8") == "original\n"


def test_store_candidate_lifecycle_and_experience(tmp_path: Path):
    store = Store(tmp_path / "clinic.db")
    store.upsert_candidates(run_id="run_1", project_id="m4-demo", candidates=[_candidate()])
    candidate = store.get_candidate("cand_test123")
    assert candidate["status"] == "proposed"
    assert store.list_candidates(project_id="m4-demo")[0]["title"] == _candidate()["title"]

    store.set_candidate_verification("cand_test123", {"status": "verified", "ok": True, "delta": 0.0})
    assert store.get_candidate("cand_test123")["status"] == "verified"

    store.add_experience(project_id="m4-demo", candidate=_candidate(), verification={"status": "verified"})
    hits = store.search_experience("m4-demo", "must-include 应答内容")
    assert hits and hits[0]["fingerprint"] == "cand_test123"
    assert store.list_experience("m4-demo")[0]["evidence"]


def test_store_experience_can_list_across_projects(tmp_path: Path):
    store = Store(tmp_path / "clinic.db")
    store.add_experience(project_id="alpha", candidate={**_candidate(), "id": "cand_alpha"})
    store.add_experience(project_id="beta", candidate={**_candidate(), "id": "cand_beta"})

    assert {row["project_id"] for row in store.list_experience()} == {"alpha", "beta"}
    assert [row["project_id"] for row in store.list_experience("alpha")] == ["alpha"]
    assert {row["project_id"] for row in store.search_experience(None, "应答内容")} == {"alpha", "beta"}


def test_web_experience_aggregates_projects_and_names(tmp_path: Path):
    db_path = tmp_path / "state.db"
    app = create_app(db_path=db_path, clinic_home=tmp_path / "home")
    store = Store(db_path)
    for project_id, name in (("alpha", "Alpha Agent"), ("beta", "Beta Agent")):
        root = tmp_path / project_id
        root.mkdir(parents=True, exist_ok=True)
        store.add_project(
            name=name,
            root=str(root),
            manifest_path=str(root / "project.yaml"),
            manifest={"id": project_id, "name": name, "root": str(root)},
        )
        store.add_experience(project_id=project_id, candidate={**_candidate(), "id": f"cand_{project_id}"})

    client = TestClient(app)
    rows = client.get("/api/experience").json()["data"]
    assert {row["project_name"] for row in rows} == {"Alpha Agent", "Beta Agent"}

    filtered = client.get("/api/experience", params={"project_id": "alpha"}).json()["data"]
    assert [row["project_id"] for row in filtered] == ["alpha"]
    assert filtered[0]["project_name"] == "Alpha Agent"

    assert client.get("/api/experience", params={"project_id": "missing"}).status_code == 404


def test_store_migrates_legacy_experience_table(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE experience (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          project_id TEXT NOT NULL,
          fingerprint TEXT NOT NULL,
          category TEXT NOT NULL,
          title TEXT NOT NULL,
          lesson TEXT NOT NULL,
          evidence_json TEXT NOT NULL DEFAULT '[]',
          created_at TEXT NOT NULL,
          UNIQUE (project_id, fingerprint)
        );
        INSERT INTO experience (project_id, fingerprint, category, title, lesson, created_at)
        VALUES ('legacy', 'cand_old', 'prompt', '旧经验', '旧教训', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    store = Store(db_path)
    row = store.list_experience("legacy")[0]
    assert row["status"] == "active"
    assert row["kind"] == "lesson"
    assert row["tags"] == []
    assert row["updated_at"] == "2026-01-01T00:00:00Z"


def test_store_experience_lifecycle_crud_and_merge(tmp_path: Path):
    store = Store(tmp_path / "clinic.db")
    first = store.create_experience(
        project_id="p1", title="A", lesson="alpha lesson", tags=["t1"], confidence=0.4
    )
    second = store.create_experience(project_id="p1", title="B", lesson="beta lesson", tags=["t2"])
    assert first["status"] == "active" and first["tags"] == ["t1"]
    assert store.get_experience(first["id"])["lesson"] == "alpha lesson"

    updated = store.update_experience(first["id"], status="deprecated", lesson="alpha v2", confidence=1.7)
    assert updated["status"] == "deprecated"
    assert updated["confidence"] == 1.0
    assert store.search_experience("p1", "alpha") == []

    merged = store.merge_experience(second["id"], first["id"])
    assert [row["id"] for row in store.list_experience("p1")] == [first["id"]]
    assert "beta lesson" in merged["lesson"]
    assert merged["tags"] == ["t1", "t2"]
    assert merged["evidence"][-1]["merged_from"] == second["id"]

    assert store.delete_experience(first["id"]) is True
    assert store.delete_experience(first["id"]) is False


def test_search_experience_scores_confidence_and_usage(tmp_path: Path):
    store = Store(tmp_path / "clinic.db")
    strong = store.create_experience(
        project_id="p1", title="alpha lesson", lesson="always answer alpha", confidence=0.95
    )
    weak = store.create_experience(
        project_id="p1", title="alpha lesson", lesson="always answer alpha", confidence=0.15
    )
    for _ in range(3):
        store.record_experience_usage([strong["id"]], success=True)

    hits = store.search_experience("p1", "alpha lesson")
    assert hits[0]["id"] == strong["id"]
    assert hits[0]["score"] > hits[1]["score"]
    assert hits[0]["usage_count"] == 3 and hits[0]["success_count"] == 3

    store.record_experience_usage([weak["id"]], success=False)
    failed = store.get_experience(weak["id"])
    assert failed is not None
    assert failed["usage_count"] == 1 and failed["success_count"] == 0


def test_global_experience_visible_in_other_projects(tmp_path: Path):
    store = Store(tmp_path / "clinic.db")
    local = store.create_experience(project_id="alpha", title="local", lesson="local lesson")
    shared = store.create_experience(
        project_id="beta", title="shared", lesson="shared lesson", scope="global"
    )

    visible = [row["id"] for row in store.list_experience("alpha")]
    assert set(visible) == {local["id"], shared["id"]}
    assert [row["id"] for row in store.list_experience("alpha", scope="project")] == [local["id"]]
    assert [row["id"] for row in store.list_experience("alpha", scope="global")] == [shared["id"]]


def test_web_experience_promote_scope_and_filter(tmp_path: Path):
    db_path = tmp_path / "state.db"
    app = create_app(db_path=db_path, clinic_home=tmp_path / "home")
    store = Store(db_path)
    for project_id in ("alpha", "beta"):
        root = tmp_path / project_id
        root.mkdir(parents=True, exist_ok=True)
        store.add_project(
            name=project_id.title(),
            root=str(root),
            manifest_path=str(root / "project.yaml"),
            manifest={"id": project_id, "name": project_id.title(), "root": str(root)},
        )
    client = TestClient(app)
    item = client.post(
        "/api/experience",
        json={"project_id": "alpha", "title": "共享经验", "lesson": "共享教训"},
    ).json()["data"]

    promoted = client.patch(f"/api/experience/{item['id']}", json={"scope": "global"})
    assert promoted.status_code == 200
    assert promoted.json()["data"]["scope"] == "global"

    beta_rows = client.get("/api/experience", params={"project_id": "beta"}).json()["data"]
    assert [row["id"] for row in beta_rows] == [item["id"]]
    assert client.get("/api/experience", params={"project_id": "beta", "scope": "project"}).json()["data"] == []
    assert client.get("/api/experience", params={"project_id": "beta", "scope": "global"}).json()["data"][0]["id"] == item["id"]

    assert client.patch(f"/api/experience/{item['id']}", json={"scope": "team"}).status_code == 400


def test_web_experience_crud_merge_and_filters(tmp_path: Path):
    db_path = tmp_path / "state.db"
    app = create_app(db_path=db_path, clinic_home=tmp_path / "home")
    store = Store(db_path)
    root = tmp_path / "alpha"
    root.mkdir(parents=True, exist_ok=True)
    store.add_project(
        name="Alpha Agent",
        root=str(root),
        manifest_path=str(root / "project.yaml"),
        manifest={"id": "alpha", "name": "Alpha Agent", "root": str(root)},
    )
    client = TestClient(app)

    created = client.post(
        "/api/experience",
        json={
            "project_id": "alpha",
            "title": "手工经验",
            "lesson": "手工教训",
            "tags": ["manual"],
            "confidence": 0.7,
        },
    )
    assert created.status_code == 201, created.text
    item = created.json()["data"]
    assert item["project_name"] == "Alpha Agent"
    assert item["status"] == "active"

    patched = client.patch(
        f"/api/experience/{item['id']}", json={"status": "deprecated", "applicability": "仅限登录场景"}
    )
    assert patched.status_code == 200
    assert patched.json()["data"]["status"] == "deprecated"
    assert patched.json()["data"]["applicability"] == "仅限登录场景"

    filtered = client.get("/api/experience", params={"status": "deprecated"}).json()["data"]
    assert [row["id"] for row in filtered] == [item["id"]]
    assert client.get("/api/experience", params={"status": "active"}).json()["data"] == []

    other = client.post(
        "/api/experience",
        json={"project_id": "alpha", "title": "另一条", "lesson": "另一条教训", "tags": ["manual"]},
    ).json()["data"]
    merged = client.post(f"/api/experience/{other['id']}/merge", json={"target_id": item["id"]})
    assert merged.status_code == 200, merged.text
    assert "另一条教训" in merged.json()["data"]["lesson"]
    assert client.get("/api/experience", params={"tag": "manual"}).json()["data"][0]["id"] == item["id"]

    deleted = client.delete(f"/api/experience/{item['id']}")
    assert deleted.status_code == 200
    assert client.delete(f"/api/experience/{item['id']}").status_code == 404
    assert client.post("/api/experience", json={"project_id": "alpha", "title": "", "lesson": ""}).status_code == 400


def _register(store: Store, spec: ProjectSpec) -> None:
    project = store.add_project(
        name=spec.name,
        root=str(spec.root),
        manifest_path=str(spec.manifest_path),
        manifest={"id": spec.id, "name": spec.name, "root": str(spec.root)},
    )
    for name, target in spec.targets.items():
        lifecycle = "managed" if target.type in {"process_http", "process"} else "external"
        store.add_target(project_id=project["id"], name=name, type_=target.type, lifecycle=lifecycle, config={})


def _tool_result(response: dict) -> dict:
    assert "error" not in response, response
    return json.loads(response["result"]["content"][0]["text"])


def test_mcp_server_exposes_clinic_tools(tmp_path: Path):
    spec = _project(tmp_path)
    taskset = _taskset(tmp_path)
    store = Store(tmp_path / "clinic.db")
    _register(store, spec)
    server = ClinicMCPServer(store, RunWorker(store, tmp_path / "home"))

    init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init["result"]["protocolVersion"]
    listed = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    assert {item["name"] for item in listed} == {
        "list_projects",
        "list_tasksets",
        "generate_taskset",
        "run_eval",
        "get_report",
        "propose_candidate",
        "verify_candidate",
    }

    projects = _tool_result(server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_projects", "arguments": {}}}))
    assert projects[0]["id"] == "m4-demo"

    run = _tool_result(
        server.handle(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "run_eval",
                    "arguments": {"project_id": "m4-demo", "target": "managed", "taskset": str(taskset), "timeout_s": 30},
                },
            }
        )
    )
    assert run["status"] == "finished", run

    tasksets = _tool_result(
        server.handle(
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "list_tasksets", "arguments": {"project_id": "m4-demo"}}}
        )
    )
    assert tasksets == [str(taskset.resolve())]

    candidates = _tool_result(
        server.handle(
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "propose_candidate", "arguments": {"run_id": run["id"]}}}
        )
    )
    candidate = next(item for item in candidates if item["category"] == "prompt")

    verified = _tool_result(
        server.handle(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "verify_candidate", "arguments": {"candidate_id": candidate["id"]}},
            }
        )
    )
    assert verified["verification"]["status"] == "verified", verified

    report = _tool_result(
        server.handle({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "get_report", "arguments": {"run_id": run["id"]}}})
    )
    assert report["summary"]["total"] == 8
    assert server.handle({"jsonrpc": "2.0", "id": 9, "method": "nope"})["error"]["code"] == -32601


def test_mcp_stdio_loop_handles_initialize_and_tools(tmp_path: Path):
    store = Store(tmp_path / "clinic.db")
    stdin = io.StringIO(
        "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                "not json",
            ]
        )
        + "\n"
    )
    stdout = io.StringIO()
    serve_stdio(store, RunWorker(store, tmp_path / "home"), stdin=stdin, stdout=stdout)
    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert responses[0]["result"]["serverInfo"]["name"] == "ease"
    assert len(responses[0]["result"]["protocolVersion"]) > 0
    assert {item["name"] for item in responses[1]["result"]["tools"]} >= {"run_eval", "verify_candidate"}
    assert responses[2]["error"]["code"] == -32700


def test_experience_ablation_reports_with_and_without(tmp_path: Path):
    spec = _project(tmp_path)
    taskset = _taskset(tmp_path)
    store = Store(tmp_path / "clinic.db")
    _register(store, spec)
    server = ClinicMCPServer(store, RunWorker(store, tmp_path / "home"))
    run = _tool_result(
        server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "run_eval",
                    "arguments": {"project_id": "m4-demo", "target": "managed", "taskset": str(taskset), "timeout_s": 30},
                },
            }
        )
    )
    candidates = _tool_result(
        server.handle(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "propose_candidate", "arguments": {"run_id": run["id"]}}}
        )
    )
    candidate = next(item for item in candidates if item["category"] == "prompt")
    _tool_result(
        server.handle(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "verify_candidate", "arguments": {"candidate_id": candidate["id"]}},
            }
        )
    )
    assert store.list_experience("m4-demo")

    ablation = experience_ablation(store, run["id"], max_tasks=1)
    row = next(item for item in ablation["candidates"] if item["candidate_id"] == candidate["id"])
    assert row["related_experience"] >= 1
    assert set(ablation["summary"]) == {"with_experience", "without_experience", "verified_rate_delta"}
    assert ablation["summary"]["with_experience"]["candidates"] >= 1


def test_web_candidate_verify_export_and_experience(tmp_path: Path):
    spec = _project(tmp_path)
    taskset = _taskset(tmp_path)
    app = create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home")
    client = TestClient(app)
    client.post("/api/projects", json={"path": str(spec.manifest_path)})
    store = Store(tmp_path / "clinic.db")
    seeded = store.create_experience(
        project_id="m4-demo",
        title="给出关键结论",
        lesson="在最终回答中明确给出关键结论，并说明限制",
        category="prompt",
        confidence=0.7,
    )
    run_id = client.post(
        "/api/runs", json={"project_id": "m4-demo", "target": "managed", "taskset": str(taskset)}
    ).json()["data"]["id"]

    deadline = time.time() + 30
    while time.time() < deadline:
        if client.get(f"/api/runs/{run_id}").json()["data"]["status"] == "finished":
            break
        time.sleep(0.2)
    else:
        raise AssertionError("run did not finish")

    suggestions = client.get(f"/api/runs/{run_id}/suggestions").json()["data"]
    candidate = next(item for item in suggestions if item["category"] == "prompt")
    candidate_id = candidate["id"]
    assert candidate["used_experience"]
    assert "[经验]" in candidate["guidance"]

    accepted = client.patch(f"/api/candidates/{candidate_id}", json={"status": "accepted"}).json()["data"]
    assert accepted["status"] == "accepted"

    verified = client.post(f"/api/candidates/{candidate_id}/verify").json()["data"]
    assert verified["verification"]["status"] == "verified", verified
    assert verified["candidate"]["status"] == "verified"
    usage = store.get_experience(seeded["id"])
    assert usage["usage_count"] == 1 and usage["success_count"] == 1

    exported = client.post(f"/api/candidates/{candidate_id}/export").json()["data"]
    assert exported["has_diff"] is True
    assert exported["writes_back"] is False
    assert Path(exported["diff_path"]).is_file()
    assert client.get(f"/api/candidates/{candidate_id}").json()["data"]["status"] == "exported"

    locked = client.patch(f"/api/candidates/{candidate_id}", json={"status": "proposed"})
    assert locked.status_code == 409
    assert locked.json()["error"]["code"] == "CANDIDATE_LOCKED"

    experience = client.get("/api/projects/m4-demo/experience", params={"q": "关键结论"}).json()["data"]
    assert experience
    assert experience[0]["category"] == "prompt"

    ablation = client.post(f"/api/runs/{run_id}/ablation").json()["data"]
    assert ablation["run_id"] == run_id
    assert ablation["candidates"]
    assert set(ablation["summary"]) == {"with_experience", "without_experience", "verified_rate_delta"}
    assert (tmp_path / "prompts" / "system.md").read_text(encoding="utf-8") == "You are a demo agent.\n"
