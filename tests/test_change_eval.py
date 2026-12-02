from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from evolva.connectors.base import Capabilities, RunRequest, TargetAdapter, Trajectory
from evolva.project.diff import encode_guidance_text, guidance_block_key
from evolva.project.manifest import ProjectSpec, TargetSpec
from evolva.project.verifier import evaluate_after_apply
from evolva.web import service
from evolva.web.change_worker import ChangeEvalWorker
from evolva.web.store import Store


class _RecordingTarget(TargetAdapter):
    kind = "fake"

    def __init__(self, answer: str):
        self.answer = answer
        self.requests: list[RunRequest] = []

    def capabilities(self) -> Capabilities:
        return Capabilities()

    def run(self, request: RunRequest) -> Trajectory:
        self.requests.append(request)
        return Trajectory(answer=self.answer)


def _spec(tmp_path: Path) -> ProjectSpec:
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "system.md").write_text("prompt\n", encoding="utf-8")
    manifest = tmp_path / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                "id: demo",
                "name: Demo",
                f"root: {tmp_path}",
                "targets:",
                "  fake:",
                "    type: http_openai",
                "    base_url: http://127.0.0.1:9/v1",
                "    model: echo",
                "surfaces:",
                "  prompt:",
                "    - prompts/*.md",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return ProjectSpec.from_file(manifest)


def _report() -> dict[str, Any]:
    return {
        "tasks": {
            "t1": {"passed": False, "score": 0.0, "skipped": False},
            "t2": {"passed": True, "score": 1.0, "skipped": False},
        }
    }


def _candidate() -> dict[str, Any]:
    return {
        "id": "cand_1",
        "guidance": "- answer ok",
        "evidence": [{"task": "t1", "check": "contains:ok"}],
        "files": [],
    }


def test_evaluate_after_apply_has_no_overlay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(tmp_path)
    fake = _RecordingTarget("ok")
    monkeypatch.setattr(spec, "build_target", lambda name, agent_config=None: fake)
    tasks = [{"id": "t1", "input": "hi", "expected_contains": ["ok"]}]

    result = evaluate_after_apply(_candidate(), _report(), spec, tasks, target_name="fake")

    assert result["status"] == "completed", result
    assert result["mode"] == "write_back"
    # A single task has no holdout group, so the improvement stays unverified.
    assert result["ok"] is False
    assert result["degraded"] is True
    assert result["verdict"] == "weak"
    assert result["holdout_missing"] is True
    assert result["before_avg"] == 0.0
    assert result["after_avg"] == 1.0
    assert result["delta"] == 1.0
    assert fake.requests
    assert all(message.get("role") != "system" for message in fake.requests[0].messages)


def test_evaluate_after_apply_unsupported_when_no_tasks(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    candidate = {**_candidate(), "evidence": [{"task": "missing"}]}

    result = evaluate_after_apply(candidate, _report(), spec, [], target_name="fake")

    assert result["status"] == "unsupported"
    assert result["mode"] == "write_back"


def test_evaluate_after_apply_unknown_target(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    result = evaluate_after_apply(_candidate(), _report(), spec, [], target_name="nope")
    assert result["status"] == "error"


def test_change_worker_persists_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(tmp_path)
    project_root = str(tmp_path)
    manifest_path = str(spec.manifest_path)
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps({"target_name": "fake", "tasks": {}}), encoding="utf-8")
    taskset_path = tmp_path / "tasks.jsonl"
    taskset_path.write_text(json.dumps({"id": "t1", "input": "hi"}) + "\n", encoding="utf-8")

    store = Store(tmp_path / "state.db")
    project = store.add_project(
        name="Demo",
        root=project_root,
        manifest_path=manifest_path,
        manifest={"id": "demo", "targets": {"fake": {"type": "http_openai"}}},
    )
    target = store.add_target(project_id=project["id"], name="fake", type_="http_openai", lifecycle="external", config={})
    run = store.create_run(project_id=project["id"], target_id=target["id"], taskset_path=str(taskset_path))
    store.update_run(run["id"], report_path=str(report_path), status="finished")
    store.upsert_candidates(
        run_id=run["id"],
        project_id=project["id"],
        candidates=[{"id": "cand_1", "title": "t", "category": "prompt"}],
    )
    store.set_candidate_status("cand_1", "verified")
    store.claim_candidate_apply("cand_1")
    store.finish_candidate_apply("cand_1", "applied")
    change = store.create_change(
        change_id="chg_1",
        project_id=project["id"],
        candidate_id="cand_1",
        run_id=run["id"],
        target_name="fake",
        status="applied",
        files=[],
        snapshot_dir=str(tmp_path / "changes" / "chg_1"),
    )

    captured: dict[str, Any] = {}

    def fake_eval(candidate, report, spec, tasks, *, target_name, max_tasks=10):
        captured.update({"candidate": candidate["id"], "target": target_name, "tasks": tasks, "max_tasks": max_tasks})
        return {
            "candidate_id": "cand_1",
            "status": "completed",
            "mode": "write_back",
            "ok": True,
            "before_avg": 0.0,
            "after_avg": 1.0,
            "delta": 1.0,
            "tasks": [],
            "regressions": [],
        }

    monkeypatch.setattr("evolva.web.change_worker.evaluate_after_apply", fake_eval)
    worker = ChangeEvalWorker(store, tmp_path / "home")
    worker._execute(change["id"])

    saved = store.get_change("chg_1")
    assert saved is not None
    assert saved["eval"]["status"] == "completed"
    assert saved["eval"]["after_avg"] == 1.0
    assert captured["candidate"] == "cand_1"
    assert captured["target"] == "fake"
    events = store.list_events(run["id"])
    assert any(event["type"] == "change_evaluated" for event in events)


class _HoldoutRegressingTarget(TargetAdapter):
    """Improves the previously failing dev task but breaks the holdout task."""

    kind = "fake"

    def capabilities(self) -> Capabilities:
        return Capabilities()

    def run(self, request: RunRequest) -> Trajectory:
        text = str(request.messages[-1].get("content") or "") if request.messages else ""
        if "holdout" in text:
            return Trajectory(answer="no answer")
        return Trajectory(answer="关键结论：已完成")


def test_degraded_after_apply_eval_and_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(tmp_path)
    prompt_path = tmp_path / "prompts" / "system.md"
    original = prompt_path.read_bytes()
    guidance = "- 在最终回答中明确给出与任务要求一致的关键结论。"
    block_key = guidance_block_key(guidance)
    block_lines = ["", "## EASE 评测建议", "", guidance, ""]
    after_bytes = encode_guidance_text(
        "prompt\n", block_lines, newline="\n", bom=False, key=block_key, kind="prompt"
    )

    tasks = [
        {"id": f"t{i}", "input": "hi", "expected_contains": ["关键结论"]} for i in range(1, 8)
    ] + [
        {
            "id": "t8",
            "input": "holdout-only",
            "expected_contains": ["关键结论"],
            "tags": ["split:holdout"],
        }
    ]
    taskset_path = tmp_path / "tasks.jsonl"
    taskset_path.write_text(
        "\n".join(json.dumps(task, ensure_ascii=False) for task in tasks) + "\n",
        encoding="utf-8",
    )
    # Before the write-back the dev tasks fail while the holdout already passes.
    report = {
        "target_name": "fake",
        "tasks": {
            **{f"t{i}": {"passed": False, "score": 0.0, "skipped": False} for i in range(1, 8)},
            "t8": {"passed": True, "score": 1.0, "skipped": False},
        },
    }
    report_path = tmp_path / "run.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")

    store = Store(tmp_path / "state.db")
    project = store.add_project(
        name="Demo",
        root=str(tmp_path),
        manifest_path=str(spec.manifest_path),
        manifest={"id": "demo", "targets": {"fake": {"type": "http_openai"}}},
    )
    target = store.add_target(
        project_id=project["id"], name="fake", type_="http_openai", lifecycle="managed", config={}
    )
    run = store.create_run(project_id=project["id"], target_id=target["id"], taskset_path=str(taskset_path))
    store.update_run(run["id"], report_path=str(report_path), status="finished")

    candidate = {
        "id": "cand_degraded",
        "title": "B4 复评回归",
        "category": "prompt",
        "guidance": guidance,
        "evidence": [{"task": "t1", "check": "contains:关键结论"}],
        "files": [
            {
                "path": "prompts/system.md",
                "anchor": "prompt",
                "before_sha256": hashlib.sha256(original).hexdigest(),
                "after_sha256": hashlib.sha256(after_bytes).hexdigest(),
                "block_lines": block_lines,
                "block_key": block_key,
                "block_kind": "prompt",
            }
        ],
    }
    store.upsert_candidates(run_id=run["id"], project_id=project["id"], candidates=[candidate])
    store.set_candidate_status(candidate["id"], "verified")

    monkeypatch.setattr(ProjectSpec, "build_target", lambda self, name, *, agent_config=None: _HoldoutRegressingTarget())

    applied = service.apply_candidate_by_id(store, tmp_path / "home", candidate["id"], confirm=True)
    change = applied["change"]
    assert change["status"] == "applied"
    assert prompt_path.read_bytes() == after_bytes

    worker = ChangeEvalWorker(store, tmp_path / "home")
    worker._execute(change["id"])

    saved = store.get_change(change["id"])
    eval_state = saved["eval"]
    assert eval_state["status"] == "completed", eval_state
    assert eval_state["verdict"] == "rejected"
    assert eval_state["degraded"] is True
    assert eval_state["groups"]["affected"]["delta"] == 1.0
    assert eval_state["groups"]["holdout"]["delta"] == -1.0
    assert eval_state["groups"]["holdout"]["regressions"] == ["t8"]

    # The change list summary keeps the degraded flag and group details.
    summarized = service.list_project_changes(store, project["id"])
    assert summarized[0]["eval"]["degraded"] is True
    assert summarized[0]["eval"]["groups"]["holdout"]["regressions"] == ["t8"]

    rolled = service.rollback_change_by_id(store, tmp_path / "home", change["id"], confirm=True)
    assert rolled["change"]["status"] == "rolled_back"
    assert prompt_path.read_bytes() == original
