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
    _capability_catalog,
    default_taskset_path,
    generate_tasks,
    parse_jsonl_text,
    render_jsonl,
    sanitize_task,
    validate_tasks,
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


def test_sanitize_keeps_tool_assertion_fields():
    cleaned = sanitize_task(
        {
            "input": "create a form",
            "expected_tools": [" form_create ", "form_open", "form_create"],
            "forbidden_tools": ["form_delete"],
            "expected_tool_sequence": ["form_open", "form_create"],
            "scorers": ["tools_used", "tool_sequence", "bogus"],
        }
    )
    assert cleaned is not None
    assert cleaned["expected_tools"] == ["form_create", "form_open"]
    assert cleaned["forbidden_tools"] == ["form_delete"]
    assert cleaned["expected_tool_sequence"] == ["form_open", "form_create"]
    assert cleaned["scorers"] == ["tools_used", "tool_sequence"]
    assert "expected_tool_sequence" not in NATIVE_ONLY_KEYS
    # Tool fields alone count as a behavior assertion.
    assert cleaned["expected_tools"]


def test_tool_fields_alone_keep_a_task_alive():
    cleaned = sanitize_task({"input": "look up the form", "forbidden_tools": ["form_delete"]})
    assert cleaned is not None
    assert cleaned["forbidden_tools"] == ["form_delete"]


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


def _skill_project(root: Path, *, session: str = "task") -> Path:
    root.mkdir(parents=True)
    (root / "skills").mkdir()
    (root / "skills" / "form.skill.md").write_text(
        "\n".join(
            [
                "---",
                "name: Form Designer",
                "description: 表单设计",
                "tools:",
                "  - form_search_field_pool",
                "  - form_save",
                "scenarios:",
                "  - form-builder",
                "---",
                "",
                "## 字段策略",
                "按业务知识设计字段。",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "skills" / "data.skill.md").write_text(
        "\n".join(
            [
                "---",
                "name: Data Agent",
                "description: 数据分析",
                "tools:",
                "  - data_list_forms",
                "  - data_query",
                "  - data_analyze",
                "scenarios:",
                "  - data-analysis",
                "---",
                "",
                "## 只读原则",
                "不修改任何数据。",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "project.yaml").write_text(
        "\n".join(
            [
                "id: skill-demo",
                "name: Skill Demo",
                f"root: {root}",
                "targets:",
                "  live:",
                "    type: http_json",
                "    base_url: http://127.0.0.1:9",
                "    path: /chat",
                f"    session: {session}",
                "    request:",
                "      scenario: '${task.scenario}'",
                "      message: '${prompt}'",
                "      sessionId: '${session_id}'",
                "    response:",
                "      answer: answer",
                "surfaces:",
                "  skills:",
                "  - skills/*.skill.md",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return root


class CaptureLLM(FakeLLM):
    def __init__(self, tasks=None, **kwargs):
        super().__init__(tasks, **kwargs)
        self.messages: list[list[dict[str, str]]] = []

    def chat_json(self, messages, **kwargs):
        self.messages.append(messages)
        return super().chat_json(messages, **kwargs)


def test_llm_context_includes_capability_catalog(tmp_path: Path):
    root = _skill_project(tmp_path / "skill-agent")
    fake = CaptureLLM([{"id": "llm-1", "input": "做一个员工表", "scorers": ["latency"]}])
    generate_tasks(root, mode="llm", limit=4, llm=fake)

    system_prompt = fake.messages[0][0]["content"]
    context = fake.messages[0][1]["content"]
    assert "cap:multi-turn" in system_prompt
    assert "Coverage contract" in system_prompt
    assert "Form Designer" in context
    assert "form_search_field_pool" in context
    assert "form-builder" in context
    assert '"session_enabled": true' in context
    for axis in ("routing", "tool-use", "confirmation", "multi-turn"):
        assert axis in context


def test_llm_draft_reports_missing_capability_coverage(tmp_path: Path):
    root = _skill_project(tmp_path / "skill-agent")
    fake = FakeLLM(
        [
            {
                "id": "form-happy",
                "input": "做一个员工登记表",
                "scenario": "form-builder",
                "scorers": ["no_tool_error"],
                "max_tool_calls": 4,
                "tags": ["cap:tool-use"],
            },
            {
                "id": "data-happy",
                "input": "分析本月报销数据",
                "scenario": "data-analysis",
                "scorers": ["latency"],
                "tags": ["cap:efficiency"],
            },
        ]
    )
    draft = generate_tasks(root, mode="llm", limit=3, llm=fake)

    assert draft.coverage is not None
    agents = {row["name"]: row for row in draft.coverage["agents"]}
    assert agents["Form Designer"]["covered"] is True
    assert agents["Data Agent"]["covered"] is True
    axes = {row["axis"]: row for row in draft.coverage["axes"]}
    assert axes["tool-use"]["covered"] is True
    assert axes["multi-turn"]["covered"] is False
    assert axes["confirmation"]["covered"] is False
    assert any("多轮上下文延续" in item for item in draft.coverage["missing"])
    assert any("没有被任何任务覆盖" in warning for warning in draft.warnings)


def test_single_turn_turns_list_becomes_input():
    cleaned = sanitize_task({"id": "one", "turns": ["你好"], "scorers": ["latency"]})
    assert cleaned is not None
    assert "turns" not in cleaned
    assert cleaned["input"] == "你好"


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


def test_quality_guard_flags_weak_ungrounded_duplicate_and_confirmation(tmp_path: Path):
    root = _skill_project(tmp_path / "skill-agent")
    fake = FakeLLM(
        [
            {"id": "weak", "input": "请介绍一下你自己", "scorers": ["latency"]},
            {
                "id": "dup-a",
                "input": "做一个员工登记表，包含姓名和部门字段",
                "scenario": "form-builder",
                "scorers": ["contains"],
                "expected_contains": ["关键结论"],
            },
            {
                "id": "dup-b",
                "input": "做一个员工登记表，包含姓名和部门字段！",
                "scenario": "form-builder",
                "scorers": ["contains"],
                "expected_contains": ["关键结论"],
            },
            {
                "id": "ungrounded",
                "input": "介绍虚构产品名XYZ 的用途",
                "scenario": "form-builder",
                "scorers": ["contains"],
                "expected_contains": ["虚构产品名XYZ"],
            },
            {
                "id": "wrong-scene",
                "input": "帮我处理这个请求",
                "scenario": "unknown-scene",
                "scorers": ["latency"],
            },
            {
                "id": "confirm",
                "input": "帮我保存这个表单",
                "scenario": "form-builder",
                "scorers": ["latency"],
                "tags": ["cap:confirmation"],
            },
        ]
    )
    draft = generate_tasks(root, mode="llm", limit=10, llm=fake)

    assert draft.quality is not None
    codes = {item["code"] for item in draft.quality["warnings"]}
    assert {"no_behavior_assertion", "ungrounded_literal", "unknown_scenario", "confirmation_weak"} <= codes
    assert "duplicate_task" in codes
    assert "dup-b" in draft.quality["dropped"]
    assert "dup-b" not in [task["id"] for task in draft.tasks]
    assert draft.to_dict()["count"] == len(draft.tasks)
    assert draft.jsonl == render_jsonl(draft.tasks)
    assert any("任务质量 duplicate_task" in warning for warning in draft.warnings)
    assert 0 <= draft.quality["score"] <= 1


def test_quality_guard_accepts_catalog_scenarios(tmp_path: Path):
    root = _skill_project(tmp_path / "skill-agent")
    tasks = []
    for index in range(27):
        scenario = "form-builder" if index % 2 == 0 else "data-analysis"
        tasks.append(
            {
                "id": f"ok-{index}",
                "input": f"业务请求编号 {index * 113}：请给出独立场景 {index} 的关键结论",
                "scenario": scenario,
                "scorers": ["contains"],
                "expected_contains": ["关键结论"],
            }
        )
    draft = generate_tasks(root, mode="llm", limit=30, llm=FakeLLM(tasks))

    assert not any(item["code"] == "unknown_scenario" for item in draft.quality["warnings"])
    assert not any(item["code"] == "ungrounded_literal" for item in draft.quality["warnings"])


def test_rules_quality_has_no_errors(tmp_path: Path):
    root = _project(tmp_path / "smart-agent")
    draft = generate_tasks(root, mode="rules", limit=12)

    assert draft.quality is not None
    assert draft.quality["errors"] == 0
    assert 0 <= draft.quality["score"] <= 1
    assert isinstance(draft.quality["warnings"], list)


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


# -- A4a: capability catalog fallback -------------------------------------


_SKILL_DOC = """---
name: designer
description: 表单设计
tools:
  - form_create
  - form_update
scenarios:
  - form-builder
---
# Designer
"""

_GUESSED_README = """# 能力
- 表单设计 Agent：根据描述生成表单 `form_create`
- 流程编排 Agent：编排审批流

## 工具
- `form_search`
"""


def _catalog_project(
    root: Path,
    *,
    capabilities_lines: list[str] | None = None,
    readme: str = "",
    skill: bool = False,
) -> ProjectSpec:
    root.mkdir(parents=True, exist_ok=True)
    lines = [
        "id: catalog-demo",
        "name: Catalog Demo",
        f"root: {root}",
        "targets:",
        "  live:",
        "    type: http_openai",
        "    base_url: http://127.0.0.1:9",
        "    model: echo",
    ]
    if skill:
        (root / "skills").mkdir(parents=True, exist_ok=True)
        (root / "skills" / "designer.skill.md").write_text(_SKILL_DOC, encoding="utf-8")
        lines.extend(["surfaces:", "  skills:", "  - skills/*.skill.md"])
    if readme:
        (root / "README.md").write_text(readme, encoding="utf-8")
    if capabilities_lines:
        lines.extend(capabilities_lines)
    manifest = root / "project.yaml"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return ProjectSpec.from_file(manifest)


_OVERRIDE_LINES = [
    "capabilities:",
    "  agents:",
    "    - name: form-designer",
    "      scenarios: [form-builder]",
    "      tools: [form_create, form_update]",
    "  axes: [routing, confirmation]",
    "  session: true",
    "  notes: 手工维护的能力目录",
]


def test_capabilities_override_wins_over_frontmatter(tmp_path: Path):
    spec = _catalog_project(tmp_path, skill=True, capabilities_lines=_OVERRIDE_LINES)
    catalog = _capability_catalog(spec)

    assert catalog["source"] == "override"
    assert [agent["name"] for agent in catalog["agents"]] == ["form-designer"]
    assert catalog["agents"][0]["source"] == "override"
    assert catalog["agents"][0]["confidence"] == "high"
    assert catalog["axes"] == ["routing", "confirmation"]
    assert catalog["session_enabled"] is True
    assert catalog["trusted_scenarios"] == ["form-builder"]
    assert catalog["notes"] == "手工维护的能力目录"
    assert {"form_create", "form_update"} <= set(catalog["tools"])


def test_override_catalog_drives_coverage_rows(tmp_path: Path):
    spec = _catalog_project(tmp_path, capabilities_lines=_OVERRIDE_LINES)
    fake = FakeLLM(
        [
            {
                "id": "form-flow",
                "input": "做一张员工登记表",
                "scenario": "form-builder",
                "scorers": ["no_tool_error"],
                "max_tool_calls": 3,
                "tags": ["cap:tool-use"],
            }
        ]
    )
    draft = generate_tasks(spec, mode="llm", limit=3, llm=fake)

    assert draft.coverage is not None
    row = draft.coverage["agents"][0]
    assert row["name"] == "form-designer"
    assert row["covered"] is True
    assert row["source"] == "override"
    axes = {item["axis"]: item for item in draft.coverage["axes"]}
    assert set(axes) == {"routing", "confirmation"}


def test_frontmatter_catalog_marks_trusted_sources(tmp_path: Path):
    spec = _catalog_project(tmp_path, skill=True)
    catalog = _capability_catalog(spec)

    assert catalog["source"] == "frontmatter"
    agent = catalog["agents"][0]
    assert agent["name"] == "designer"
    assert agent["source"] == "frontmatter"
    assert agent["confidence"] == "medium"
    assert catalog["trusted_scenarios"] == ["form-builder"]
    assert "tool-use" in catalog["axes"]
    assert "confirmation" in catalog["axes"]


def test_readme_inference_marks_guessed_without_scenario_gating(tmp_path: Path):
    spec = _catalog_project(tmp_path, readme=_GUESSED_README)
    catalog = _capability_catalog(spec)

    assert catalog["source"] == "guessed"
    names = [agent["name"] for agent in catalog["agents"]]
    assert names == ["表单设计 Agent", "流程编排 Agent"]
    assert all(agent["source"] == "guessed" and agent["confidence"] == "low" for agent in catalog["agents"])
    assert {"form_create", "form_search"} <= set(catalog["tools"])
    assert catalog["trusted_scenarios"] == []

    quality = validate_tasks(
        [{"id": "guess-scenario", "input": "随便问", "scenario": "made-up-flow", "expected_contains": ["行为结果"]}],
        spec,
        catalog,
    )
    assert not any(item["code"] == "unknown_scenario" for item in quality["warnings"])


def test_declared_scenarios_gate_unknown_scenario(tmp_path: Path):
    spec = _catalog_project(tmp_path, capabilities_lines=_OVERRIDE_LINES)
    catalog = _capability_catalog(spec)

    tasks = [
        {"id": "known", "input": "已知场景", "scenario": "form-builder", "expected_contains": ["行为结果"]},
        {"id": "unknown", "input": "未知场景", "scenario": "unknown-flow", "expected_contains": ["行为结果"]},
    ]
    quality = validate_tasks(tasks, spec, catalog)
    flagged = {item["task_id"] for item in quality["warnings"] if item["code"] == "unknown_scenario"}
    assert flagged == {"unknown"}


def test_no_catalog_sources_yields_null_coverage(tmp_path: Path):
    spec = _catalog_project(tmp_path)
    catalog = _capability_catalog(spec)
    assert catalog["source"] == "none"
    assert catalog["agents"] == []
    assert catalog["axes"] == []

    draft = generate_tasks(
        spec,
        mode="llm",
        limit=3,
        llm=FakeLLM([{"id": "llm-1", "input": "你好", "scorers": ["latency"]}]),
    )
    assert draft.llm_used is True
    assert draft.coverage is None
    assert draft.quality is not None
    assert not any("没有被任何任务覆盖" in warning for warning in draft.warnings)
