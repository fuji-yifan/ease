from __future__ import annotations

import json
from pathlib import Path

import pytest

from evolva.project.advisor import build_suggestions, load_suggestions, write_suggestions
from evolva.project.diff import upsert_guidance_block
from evolva.project.manifest import ProjectSpec
from evolva.project.safety import PathGuard, UnsafePathError
from evolva.project.scanner import scan_surfaces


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
    assert "42" in prompt["guidance"]
    assert prompt["writes_back"] is False
    assert prompt["files"][0]["path"] == "prompts/system.md"
    assert "a/prompts/system.md" in prompt["files"][0]["diff"]
    assert "EASE" in prompt["files"][0]["diff"]
    assert {row["task"] for row in prompt["evidence"]} == {"t2"}

    assert by_category["safety"]["risk"] == "medium"
    assert by_category["efficiency"]["evidence"]

    # The inspected project must be untouched.
    assert (tmp_path / "prompts" / "system.md").read_text(encoding="utf-8") == original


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
