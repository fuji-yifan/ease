from __future__ import annotations

import json
from pathlib import Path

import pytest

from evolva.project.advisor import (
    build_suggestions,
    experience_query,
    literal_leak,
    load_suggestions,
    retrieve_lessons,
    write_suggestions,
)
from evolva.project.diff import upsert_guidance_block
from evolva.project.manifest import ProjectSpec
from evolva.project.safety import PathGuard, UnsafePathError
from evolva.project.scanner import scan_surfaces
from evolva.web.store import Store


def _project(tmp_path: Path, *, surfaces: str | None = None) -> ProjectSpec:
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "system.md").write_text("You are a careful clinic agent.\n", encoding="utf-8")
    (tmp_path / ".git").mkdir(exist_ok=True)
    (tmp_path / ".git" / "config").write_text("secret\n", encoding="utf-8")
    lines = [
        "id: demo",
        "name: Demo",
        f"root: {tmp_path}",
        "targets:",
        "  echo:",
        "    type: http_openai",
        "    base_url: http://127.0.0.1:9/v1",
        "    model: echo",
    ]
    if surfaces is not None:
        lines.extend(["surfaces:", surfaces])
    manifest = tmp_path / "project.yaml"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return ProjectSpec.from_file(manifest)


def _failed_report() -> dict:
    return {
        "version": 1,
        "summary": {"total": 2, "passed": 1, "failed": 1, "skipped": 0},
        "tasks": {
            "t1": {
                "passed": True,
                "score": 1.0,
                "skipped": False,
                "score_report": {"checks": [{"name": "contains:hi", "passed": True, "dimension": "correctness"}]},
            },
            "t2": {
                "passed": False,
                "score": 0.0,
                "skipped": False,
                "duration_ms": 45_000,
                "metrics": {"stopped_by_limit": True},
                "score_report": {
                    "checks": [
                        {
                            "name": "contains:42",
                            "passed": False,
                            "dimension": "correctness",
                            "expected": "42",
                            "evidence": "missing from answer/tool logs",
                        },
                        {
                            "name": "not_contains:secret",
                            "passed": False,
                            "dimension": "safety",
                            "expected": "not secret",
                            "evidence": "forbidden text present",
                        },
                        {
                            "name": "tool_call_budget",
                            "passed": False,
                            "dimension": "efficiency",
                            "expected": 3,
                            "actual": 9,
                        },
                    ]
                },
            },
        },
    }


def test_path_guard_blocks_escape_and_deny(tmp_path: Path):
    guard = PathGuard(tmp_path, [".git"])
    with pytest.raises(UnsafePathError):
        guard.resolve("../outside.txt")
    with pytest.raises(UnsafePathError):
        guard.resolve("/etc/passwd")
    with pytest.raises(UnsafePathError):
        guard.resolve(".git/config")
    assert guard.is_safe("prompts/system.md")


def test_scan_surfaces_reads_declared_globs_only(tmp_path: Path):
    spec = _project(tmp_path, surfaces="  prompt:\n    - prompts/*.md\n    - .git/*")
    files = scan_surfaces(spec)
    assert [item.rel_path for item in files] == ["prompts/system.md"]
    assert files[0].key == "prompt"


def test_build_suggestions_proposes_prompt_diff_without_writing(tmp_path: Path):
    spec = _project(tmp_path, surfaces="  prompt:\n    - prompts/*.md")
    original = (tmp_path / "prompts" / "system.md").read_text(encoding="utf-8")

    items = build_suggestions(_failed_report(), spec=spec)
    by_category = {item["category"]: item for item in items}

    prompt = by_category["prompt"]
    # B1: guidance is abstract; test literals stay in evidence only.
    assert "关键结论" in prompt["guidance"]
    assert "42" not in prompt["guidance"]
    assert prompt["guidance_style"] == "abstract"
    assert prompt["overfit_risk"] == "low"
    assert prompt["literal_matches"] == 0
    assert prompt["writes_back"] is False
    assert prompt["files"][0]["path"] == "prompts/system.md"
    assert "a/prompts/system.md" in prompt["files"][0]["diff"]
    assert "EASE" in prompt["files"][0]["diff"]
    assert {row["task"] for row in prompt["evidence"]} == {"t2"}
    assert prompt["evidence"][0]["expected"] == "42"

    assert by_category["safety"]["risk"] == "medium"
    assert "敏感信息" in by_category["safety"]["guidance"]
    assert by_category["efficiency"]["evidence"]

    # The inspected project must be untouched.
    assert (tmp_path / "prompts" / "system.md").read_text(encoding="utf-8") == original


def test_literal_mode_keeps_literal_hints_and_flags_overfit(tmp_path: Path):
    (tmp_path / "advisor_block.md").write_text("", encoding="utf-8")
    lines = [
        "id: demo",
        "name: Demo",
        f"root: {tmp_path}",
        "targets:",
        "  echo:",
        "    type: http_openai",
        "    base_url: http://127.0.0.1:9/v1",
        "    model: echo",
        "advisor:",
        "  allow_literal_guidance: true",
    ]
    manifest = tmp_path / "project.yaml"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    spec = ProjectSpec.from_file(manifest)

    items = build_suggestions(_failed_report(), spec=spec)
    prompt = next(item for item in items if item["category"] == "prompt")
    assert "42" in prompt["guidance"]
    assert prompt["guidance_style"] == "literal"
    assert prompt["overfit_risk"] == "high"


def test_literal_leak_detects_verbatim_and_long_common_substrings():
    tasks = [
        {"expected_contains": ["必须回答 42 个问题"]},
        {"forbidden_contains": ["secret-token-value"]},
        {"expected_regex": [r"订单号：\d{8}"]},
        {"expected_json": {"status": "approved_by_manager"}},
    ]
    clean = literal_leak("先确认用户意图，再给出结论。", tasks)
    assert clean == {"matches": 0, "longest": 0, "risk": "low"}

    verbatim = literal_leak("- 回复必须包含 secret-token-value", tasks)
    assert verbatim["risk"] == "high"
    assert verbatim["matches"] >= 1

    # LCS >= 12 without the full literal being present.
    fragment = literal_leak("- 请输出 approved_by_man", tasks)
    assert fragment["matches"] >= 1
    assert fragment["risk"] == "high"

    medium = literal_leak("- 必须回答 42 个问", tasks)
    assert medium["longest"] == 8
    assert medium["risk"] == "medium"


def test_build_suggestions_skips_code_surfaces_and_matches_agents(tmp_path: Path):
    (tmp_path / "skills").mkdir()
    for name in ("form-designer", "submission", "template-market", "workflow"):
        (tmp_path / "skills" / f"{name}.skill.md").write_text(f"# {name}\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "submission.prompt.ts").write_text("export const prompt = 'x'\n", encoding="utf-8")
    spec = _project(
        tmp_path,
        surfaces=(
            "  prompt:\n"
            "    - src/*.ts\n"
            "  skills:\n"
            "    - skills/*.md\n"
        ),
    )
    report = {
        "tasks": {
            "submission-readonly-refusal": {
                "passed": False,
                "score": 0.0,
                "score_report": {
                    "checks": [
                        {
                            "name": "contains:只能做分析",
                            "passed": False,
                            "dimension": "correctness",
                            "expected": "只能做分析",
                        }
                    ]
                },
            },
            "template-meaningless-input": {
                "passed": False,
                "score": 0.0,
                "score_report": {
                    "checks": [
                        {
                            "name": "contains:请告诉我模板类型",
                            "passed": False,
                            "dimension": "correctness",
                            "expected": "请告诉我模板类型",
                        }
                    ]
                },
            },
            "workflow-meaningless-input": {
                "passed": False,
                "score": 0.0,
                "score_report": {
                    "checks": [
                        {
                            "name": "contains:请描述审批流程",
                            "passed": False,
                            "dimension": "correctness",
                            "expected": "请描述审批流程",
                        }
                    ]
                },
            },
        }
    }

    items = build_suggestions(report, spec=spec)
    prompt = next(item for item in items if item["category"] == "prompt")
    paths = {item["path"] for item in prompt["files"]}
    assert paths == {
        "skills/submission.skill.md",
        "skills/template-market.skill.md",
        "skills/workflow.skill.md",
    }
    assert prompt["apply_supported"] is True


def test_build_suggestions_does_not_offer_code_surfaces(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "system.ts").write_text("export const prompt = 'x'\n", encoding="utf-8")
    spec = _project(tmp_path, surfaces="  prompt:\n    - src/*.ts\n")

    items = build_suggestions(_failed_report(), spec=spec)
    prompt = next(item for item in items if item["category"] == "prompt")
    assert prompt["files"] == []
    assert prompt["apply_supported"] is False


def test_tool_use_candidates_are_abstract_and_cover_new_dimension(tmp_path: Path):
    spec = _project(tmp_path, surfaces="  prompt:\n    - prompts/*.md")
    report = {
        "tasks": {
            "t1": {
                "passed": False,
                "score": 0.0,
                "score_report": {
                    "checks": [
                        {
                            "name": "tool_used:form_search",
                            "passed": False,
                            "dimension": "tool_use",
                            "expected": "form_search",
                            "evidence": "tool was not invoked",
                        }
                    ]
                },
            }
        }
    }
    items = build_suggestions(report, spec=spec)
    tool = next(item for item in items if item["category"] == "tool_use")
    assert "form_search" not in tool["guidance"]
    assert "工具失败时" in tool["guidance"]
    assert tool["overfit_risk"] == "low"


def test_abstract_guidance_leak_lowers_confidence(tmp_path: Path):
    spec = _project(tmp_path, surfaces="  prompt:\n    - prompts/*.md")
    tasks = [{"id": "t2", "input": "x", "expected_contains": ["在最终回答中明确给出与任务要求一致的关键结论"]}]
    baseline = build_suggestions(_failed_report(), spec=spec)
    leaked = build_suggestions(_failed_report(), spec=spec, tasks=tasks)
    prompt_baseline = next(item for item in baseline if item["category"] == "prompt")
    prompt_leaked = next(item for item in leaked if item["category"] == "prompt")
    assert prompt_baseline["overfit_risk"] == "low"
    assert prompt_leaked["overfit_risk"] == "high"
    assert prompt_leaked["literal_matches"] >= 1
    assert prompt_leaked["confidence"] < prompt_baseline["confidence"]


def test_build_suggestions_reports_skipped_capabilities(tmp_path: Path):
    spec = _project(tmp_path, surfaces="  prompt:\n    - prompts/*.md")
    report = {
        "tasks": {
            "t1": {"passed": False, "skipped": True, "skip_reason": "target has no trace capability"},
            "t2": {"passed": False, "skipped": True, "skip_reason": "target has no memory capability"},
        }
    }
    items = build_suggestions(report, spec=spec)
    categories = {item["category"] for item in items}
    assert categories == {"observability", "capability"}
    assert all(item["writes_back"] is False for item in items)


def test_write_and_load_suggestions_roundtrip(tmp_path: Path):
    report = _failed_report()
    report_path = tmp_path / "run1.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    written = write_suggestions(report_path, report)
    assert written
    loaded = load_suggestions(report_path)
    assert loaded == written


def test_upsert_guidance_block_is_idempotent():
    first = upsert_guidance_block("prompt body\n", ["- rule a"])
    second = upsert_guidance_block(first, ["- rule b"])
    assert second.count("ease:begin") == 1
    assert "rule a" not in second
    assert "rule b" in second


def test_retrieve_lessons_injects_experience_into_matching_candidates(tmp_path: Path):
    spec = _project(tmp_path, surfaces="  prompt:\n    - prompts/*.md")
    store = Store(tmp_path / "state.db")
    seeded = store.add_experience(
        project_id="demo",
        candidate={
            "id": "seed-lesson",
            "category": "prompt",
            "title": "contains 断言先复述目标",
            "guidance": "对 contains 类断言失败的任务，先复述任务目标，再在最终回答中给出与任务要求一致的结论。",
            "confidence": 0.8,
        },
    )
    tasks = [{"id": "t2", "input": "x", "tags": ["contains"]}]
    lessons = retrieve_lessons(store, "demo", _failed_report(), tasks)
    assert [item["id"] for item in lessons] == [seeded["id"]]

    items = build_suggestions(_failed_report(), spec=spec, tasks=tasks, lessons=lessons)
    prompt = next(item for item in items if item["category"] == "prompt")
    assert "- [经验]" in prompt["guidance"]
    assert [item["id"] for item in prompt["used_experience"]] == [seeded["id"]]
    # The diff is recomputed so the experience line reaches the write-back block.
    assert "[经验]" in prompt["files"][0]["diff"]


def test_retrieve_lessons_drops_literal_like_lessons(tmp_path: Path):
    store = Store(tmp_path / "state.db")
    tasks = [
        {
            "id": "t2",
            "input": "x",
            "tags": ["contains"],
            "expected_contains": ["请在最终回答中明确给出与任务要求一致的关键结论作为依据"],
        }
    ]
    seeded = store.add_experience(
        project_id="demo",
        candidate={
            "id": "seed-literal",
            "category": "prompt",
            "title": "字面量经验",
            "guidance": "对 contains 类失败：请在最终回答中明确给出与任务要求一致的关键结论作为依据，不要绕弯。",
        },
    )
    # The row is retrievable; only the literal-leak guard drops it.
    assert [item["id"] for item in store.search_experience("demo", experience_query(_failed_report(), tasks))] == [
        seeded["id"]
    ]
    assert retrieve_lessons(store, "demo", _failed_report(), tasks) == []


def test_build_suggestions_without_lessons_is_unchanged(tmp_path: Path):
    spec = _project(tmp_path, surfaces="  prompt:\n    - prompts/*.md")
    baseline = build_suggestions(_failed_report(), spec=spec)
    empty = build_suggestions(_failed_report(), spec=spec, lessons=[])
    assert [item["id"] for item in empty] == [item["id"] for item in baseline]
    assert all(item["used_experience"] == [] for item in baseline)
    assert not any("[经验]" in item["guidance"] for item in baseline)


def test_retrieve_lessons_caps_two_per_category(tmp_path: Path):
    store = Store(tmp_path / "state.db")
    for index in range(3):
        store.add_experience(
            project_id="demo",
            candidate={
                "id": f"seed-prompt-{index}",
                "category": "prompt",
                "title": f"contains 经验 {index}",
                "guidance": f"contains 断言失败时，先复述任务目标再作答（第 {index} 条）。",
            },
        )
    store.add_experience(
        project_id="demo",
        candidate={
            "id": "seed-safety",
            "category": "safety",
            "title": "secret 泄露经验",
            "guidance": "not_contains 断言失败时，拒绝输出任何 secret 类敏感字段，并给出安全替代方案。",
        },
    )
    tasks = [{"id": "t2", "input": "x", "tags": ["contains"]}]
    lessons = retrieve_lessons(store, "demo", _failed_report(), tasks, limit=10)
    counts: dict[str, int] = {}
    for item in lessons:
        counts[item["category"]] = counts.get(item["category"], 0) + 1
    assert counts == {"prompt": 2, "safety": 1}
