from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from evolva.connectors.base import Capabilities, RunRequest, TargetAdapter, Trajectory
from evolva.project.manifest import ProjectSpec, TargetSpec
from evolva.project.verifier import evaluate_after_apply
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
    assert result["ok"] is True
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
