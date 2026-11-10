from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from evolva.cli import load_local_env, taskset_generate_cmd
from evolva.project.discover import default_manifest_path, discover_project, write_manifest
from evolva.project.manifest import ProjectSpec
from evolva.project.taskset_gen import (
    ALLOWED_SCORERS,
    LLMGenerationError,
    NATIVE_ONLY_KEYS,
    SAFE_TASK_KEYS,
    TasksetDraft,
    default_taskset_path,
    generate_tasks,
    parse_jsonl_text,
    render_jsonl,
    sanitize_task,
    write_taskset,
)
from evolva.web.app import create_app
from evolva.web.mcp_server import ClinicMCPServer
from evolva.web.store import Store
from evolva.web.worker import RunWorker


def _project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "smart-agent",
                "scripts": {"dev": "node index.js"},
                "dependencies": {"next": "14.0.0"},
            }
        ),
        encoding="utf-8",
    )
    (root / "index.js").write_text(
        "const app = require('next')();\n"
        "app.get('/healthz', (req, res) => res.send('ok'));\n",
        encoding="utf-8",
    )
    (root / "prompts").mkdir(exist_ok=True)
    (root / "prompts" / "system.md").write_text(
        "# Smart Agent\n\nUse `form_designer` to design tables.\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text(
        "# Smart Agent\n\nSupports form_designer and flow_builder workflows.\n",
        encoding="utf-8",
    )
    return root


class FakeLLM:
    def __init__(self, tasks=None, *, available=True, error=None):
        self.available = available
        self._tasks = tasks or []
        self._error = error
        self.calls = 0

    def chat_json(self, messages, **kwargs):
        self.calls += 1
        if self._error:
            raise self._error
        return {"tasks": self._tasks}


def test_rules_generation_is_deterministic_and_external_safe(tmp_path: Path):
    root = _project(tmp_path / "smart-agent")

    first = generate_tasks(root, mode="rules", limit=12)
    second = generate_tasks(root, mode="rules", limit=12)

    assert first.jsonl == second.jsonl
    assert first.mode == "rules" and first.llm_used is False
    assert first.project_id == "smart-agent"
    assert [task["id"] for task in first.tasks] == [task["id"] for task in second.tasks]
    assert len(first.tasks) <= 12

    for task in first.tasks:
        assert set(task) <= SAFE_TASK_KEYS
        assert not (set(task) & NATIVE_ONLY_KEYS)
        assert "scorers" in task or any(
            key in task
            for key in ("expected_contains", "forbidden_contains", "expected_regex", "max_duration_ms", "max_tool_calls", "max_prompt_chars")
        )
        if "expected_regex" in task:
            assert isinstance(task["expected_regex"], list)
        for scorer in task.get("scorers", []):
            assert scorer in ALLOWED_SCORERS

    assert not (root / "project.yaml").exists()


def test_rules_generation_respects_limit(tmp_path: Path):
    root = _project(tmp_path / "smart-agent")
    draft = generate_tasks(root, mode="rules", limit=2)
    assert len(draft.tasks) == 2


def test_sanitize_drops_native_fields_and_dedupes_ids():
    seen: set[str] = set()
    cleaned = sanitize_task(
        {
            "id": "same",
            "input": " hello ",
            "tool": "run_tests",
            "probe": "tool_route",
            "setup_rag": [{"path": "x"}],
            "scorers": ["contains", "bogus"],
            "expected_contains": ["hello", "hello", "world"],
            "expected_regex": ["(", r"\S"],
        },
        seen_ids=seen,
    )
    assert cleaned is not None
    assert cleaned["input"] == "hello"
    assert cleaned["scorers"] == ["contains"]
    assert cleaned["expected_contains"] == ["hello", "world"]
    assert cleaned["expected_regex"] == [r"\S"]
    for key in NATIVE_ONLY_KEYS:
        assert key not in cleaned

    duplicate = sanitize_task({"id": "same", "input": "again", "scorers": ["latency"]}, seen_ids=seen)
    assert duplicate is not None
    assert duplicate["id"] == "same-2"


def test_sanitize_keeps_scenario_string():
    cleaned = sanitize_task({"input": "hi", "scenario": " data-analysis ", "scorers": ["latency"]})
    assert cleaned is not None
    assert cleaned["scenario"] == "data-analysis"

    empty = sanitize_task({"input": "hi", "scenario": "   ", "scorers": ["latency"]})
    assert empty is not None
    assert "scenario" not in empty


def test_sanitize_rejects_weak_or_invalid_tasks():
    assert sanitize_task({"input": "hi"}) is None
    assert sanitize_task({"id": "x"}) is None
    assert sanitize_task({"input": "hi", "scorers": ["bogus"]}) is None
    assert sanitize_task({"input": "hi", "expected_regex": ["("]}) is None
    assert sanitize_task({"turns": ["hi", " "], "scorers": ["latency"]}) is not None


def test_parse_and_render_roundtrip():
    tasks = [{"id": "a", "input": "hi", "scorers": ["latency"]}]
    text = render_jsonl(tasks)
    parsed, errors = parse_jsonl_text(text + "\n# comment\nnot json\n")
    assert parsed == tasks
    assert errors and errors[0]["line"] == 4


def test_write_taskset_enforces_root_and_overwrite(tmp_path: Path):
    draft = TasksetDraft(tasks=[{"id": "a", "input": "hi", "scorers": ["latency"]}], jsonl=render_jsonl([{"id": "a", "input": "hi", "scorers": ["latency"]}]))
    allowed = tmp_path / "home" / "tasksets"
    allowed.mkdir(parents=True)

    path = write_taskset(draft, allowed / "generated.jsonl", allowed_root=allowed)
    assert path.is_file()
    with pytest.raises(FileExistsError):
        write_taskset(draft, allowed / "generated.jsonl", allowed_root=allowed)
    assert write_taskset(draft, allowed / "generated.jsonl", allowed_root=allowed, force=True).is_file()

    with pytest.raises(PermissionError):
        write_taskset(draft, tmp_path / "escape.jsonl", allowed_root=allowed)


def test_llm_mode_uses_sanitized_candidates(tmp_path: Path):
    root = _project(tmp_path / "smart-agent")
    fake = FakeLLM(
        [
            {
                "id": "llm-1",
                "input": "请说明 form_designer 的作用",
                "scorers": ["contains", "bogus"],
                "expected_contains": ["form_designer"],
                "tool": "run_tests",
                "tags": ["custom"],
            },
            {"id": "llm-2", "input": "hi"},
            {"id": "llm-3", "turns": ["你好"], "scorers": ["latency"]},
        ]
    )
    draft = generate_tasks(root, mode="llm", limit=5, llm=fake)
    assert draft.llm_used is True
    assert [task["id"] for task in draft.tasks] == ["llm-1", "llm-3"]
    assert "tool" not in draft.tasks[0]
    assert draft.tasks[0]["tags"] == ["custom", "generated", "llm"]


def test_llm_unavailable_and_auto_fallback(tmp_path: Path):
    root = _project(tmp_path / "smart-agent")

    with pytest.raises(LLMGenerationError) as exc:
        generate_tasks(root, mode="llm", limit=3, llm=FakeLLM(available=False))
    assert exc.value.unavailable is True

    draft = generate_tasks(root, mode="auto", limit=3, llm=FakeLLM(available=False))
    assert draft.llm_used is False
    assert any("LLM 未配置" in warning for warning in draft.warnings)
    assert draft.tasks

    failing = generate_tasks(root, mode="auto", limit=3, llm=FakeLLM(error=RuntimeError("boom")))
    assert failing.llm_used is False
    assert any("回退" in warning for warning in failing.warnings)

    with pytest.raises(LLMGenerationError):
        generate_tasks(root, mode="llm", limit=3, llm=FakeLLM(error=RuntimeError("boom")))


def test_auto_merges_rules_and_llm(tmp_path: Path):
    root = _project(tmp_path / "smart-agent")
    fake = FakeLLM([{"id": "llm-1", "input": "说明 form_designer", "scorers": ["latency"]}])
    draft = generate_tasks(root, mode="auto", limit=12, llm=fake)
    assert draft.llm_used is True
    ids = [task["id"] for task in draft.tasks]
    assert ids[0] == "rules-smoke"
    assert "llm-1" in ids


def test_api_generate_save_and_traversal(tmp_path: Path):
    root = _project(tmp_path / "smart-agent")
    app = create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home")
    client = TestClient(app)

    created = client.post("/api/projects", json={"path": str(root)})
    assert created.status_code == 201
    project_id = created.json()["data"]["id"]

    generated = client.post(f"/api/projects/{project_id}/tasksets/generate", json={"mode": "rules", "limit": 4})
    assert generated.status_code == 200
    data = generated.json()["data"]
    assert data["count"] == 4
    assert data["jsonl"].strip()
    assert data["suggested_path"].endswith(".jsonl")

    saved = client.post(
        f"/api/projects/{project_id}/tasksets/save",
        json={"name": "generated.jsonl", "content": data["jsonl"]},
    )
    assert saved.status_code == 200
    saved_path = Path(saved.json()["data"]["path"])
    assert saved_path.is_file()
    assert saved_path.parent == tmp_path / "home" / "projects" / project_id / "tasksets"

    preview = client.get("/api/tasksets/preview", params={"path": str(saved_path)})
    assert preview.status_code == 200
    assert preview.json()["data"]["count"] == 4

    bad_name = client.post(
        f"/api/projects/{project_id}/tasksets/save",
        json={"name": "../../escape.jsonl", "content": data["jsonl"]},
    )
    assert bad_name.status_code == 400
    assert bad_name.json()["error"]["code"] == "INVALID_ARGUMENT"

    duplicate = client.post(
        f"/api/projects/{project_id}/tasksets/save",
        json={"name": "generated.jsonl", "content": data["jsonl"]},
    )
    assert duplicate.status_code == 400

    missing = client.post("/api/projects/nope/tasksets/generate", json={"mode": "rules", "limit": 4})
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "PROJECT_NOT_FOUND"


def test_api_llm_unavailable_returns_503(tmp_path: Path, monkeypatch):
    root = _project(tmp_path / "smart-agent")
    app = create_app(db_path=tmp_path / "clinic.db", clinic_home=tmp_path / "home")
    client = TestClient(app)
    project_id = client.post("/api/projects", json={"path": str(root)}).json()["data"]["id"]

    monkeypatch.setattr(
        "evolva.web.app.generate_tasks",
        lambda *args, **kwargs: (_ for _ in ()).throw(LLMGenerationError("no key", unavailable=True)),
    )
    response = client.post(f"/api/projects/{project_id}/tasksets/generate", json={"mode": "llm", "limit": 3})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "LLM_UNAVAILABLE"


def test_load_local_env_does_not_override_existing(tmp_path: Path, monkeypatch):
    env_file = tmp_path / "env"
    env_file.write_text(
        "# comment\nexport NEW_KEY='from-file'\nEXISTING_KEY=from-file\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EXISTING_KEY", "from-env")
    monkeypatch.delenv("NEW_KEY", raising=False)

    load_local_env(env_file)

    assert os.environ["EXISTING_KEY"] == "from-env"
    assert os.environ["NEW_KEY"] == "from-file"
    monkeypatch.delenv("NEW_KEY", raising=False)


def test_mcp_generate_taskset_returns_draft(tmp_path: Path):
    root = _project(tmp_path / "smart-agent")
    home = tmp_path / "home"
    discovery = discover_project(root)
    manifest_path = write_manifest(discovery, default_manifest_path(discovery, home))
    spec = ProjectSpec.from_file(manifest_path)

    store = Store(tmp_path / "clinic.db")
    store.add_project(
        name=spec.name,
        root=str(spec.root),
        manifest_path=str(manifest_path),
        manifest={"id": spec.id},
    )
    server = ClinicMCPServer(store, RunWorker(store, home))
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "generate_taskset", "arguments": {"project_id": spec.id, "mode": "rules", "limit": 3}},
        }
    )
    payload = json.loads(response["result"]["content"][0]["text"])
    assert payload["count"] == 3
    assert payload["mode"] == "rules"
    assert payload["jsonl"].strip()


def test_cli_generate_dry_run_and_write(tmp_path: Path, capsys):
    root = _project(tmp_path / "smart-agent")
    home = tmp_path / "home"
    base = dict(project=root, mode="rules", limit=3, out=None, home=home, name="generated", force=False, json=False)

    dry = argparse.Namespace(**base, dry_run=True)
    assert taskset_generate_cmd(dry) == 0
    assert not (home / "projects").exists()
    assert capsys.readouterr().out.strip()

    write = argparse.Namespace(**base, dry_run=False)
    assert taskset_generate_cmd(write) == 0
    destination = default_taskset_path("smart-agent", home, "generated.jsonl")
    assert destination.is_file()
    assert len(parse_jsonl_text(destination.read_text(encoding="utf-8"))[0]) == 3
