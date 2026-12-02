from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from evolva.connectors.base import Capabilities, RunRequest, TargetAdapter, Trajectory
from evolva.project.manifest import ProjectSpec, TargetSpec
from evolva.project.splits import resolve_splits
from evolva.project.verifier import verification_settings, verify_candidate


class _ScriptedTarget(TargetAdapter):
    kind = "fake"

    def __init__(self, answers: dict[str, str]):
        self.answers = answers
        self.requests: list[RunRequest] = []

    def capabilities(self) -> Capabilities:
        return Capabilities()

    def run(self, request: RunRequest) -> Trajectory:
        self.requests.append(request)
        return Trajectory(answer=self.answers.get(request.task_id, ""))


def _spec(tmp_path: Path, verification: dict | None = None) -> ProjectSpec:
    return ProjectSpec(
        id="demo",
        name="Demo",
        root=tmp_path,
        targets={
            "fake": TargetSpec(
                name="fake",
                type="http_openai",
                config={"base_url": "http://127.0.0.1:9/v1", "model": "echo"},
            )
        },
        verification=verification or {},
    )


def _tasks(count: int = 8, holdout: bool = True) -> list[dict]:
    rows = [
        {"id": f"t{i}", "input": "hi", "expected_contains": ["关键结论"]}
        for i in range(1, count + 1)
    ]
    if holdout:
        rows[-1]["tags"] = ["split:holdout"]
    return rows


def _report(results: dict[str, tuple[bool, float]]) -> dict:
    return {
        "tasks": {
            task_id: {"passed": passed, "score": score, "skipped": False}
            for task_id, (passed, score) in results.items()
        }
    }


def _candidate(evidence: list[str], guidance: str = "- 明确给出关键结论") -> dict:
    return {
        "id": "cand_1",
        "guidance": guidance,
        "files": [],
        "evidence": [{"task": task_id} for task_id in evidence],
    }


GOOD = {f"t{i}": "关键结论" for i in range(1, 9)}


def test_verification_settings_merge_and_clamp(tmp_path: Path) -> None:
    spec = _spec(tmp_path, verification={"min_delta": "0.1", "max_holdout": 5, "max_affected": -1})
    settings = verification_settings(spec, {"min_delta": 0.05, "max_affected": None})
    assert settings["min_delta"] == 0.05
    assert settings["max_holdout"] == 5
    assert settings["max_affected"] == 0
    assert settings["max_regression"] == 3
    assert settings["holdout_epsilon"] == 0.02


def test_verification_settings_default_max_only_touches_int_keys(tmp_path: Path) -> None:
    settings = verification_settings(_spec(tmp_path), default_max=10)
    assert {settings[key] for key in ("max_affected", "max_regression", "max_holdout")} == {10}
    assert settings["min_delta"] == 0.02


def test_resolve_splits_explicit_tags_win() -> None:
    splits = resolve_splits(
        [
            {"id": "a", "tags": ["split:holdout"]},
            {"id": "b"},
            {"id": "c", "tags": ["split:dev"]},
        ]
    )
    assert splits["mode"] == "explicit"
    assert splits["holdout"] == {"a"}
    assert splits["dev"] == {"b", "c"}


def test_resolve_splits_auto_is_deterministic() -> None:
    tasks = _tasks(count=8, holdout=False)
    first = resolve_splits(tasks)
    second = resolve_splits(list(tasks))
    assert first == second
    assert first["mode"] == "auto"
    expected = {
        task["id"]
        for task in tasks
        if int(hashlib.sha256(task["id"].encode("utf-8")).hexdigest()[:8], 16) % 5 == 0
    }
    assert first["holdout"] == expected
    assert first["dev"] == {task["id"] for task in tasks} - expected


def test_resolve_splits_none_below_eight_tasks() -> None:
    splits = resolve_splits(_tasks(count=3, holdout=False))
    assert splits["mode"] == "none"
    assert splits["holdout"] == set()
    assert splits["dev"] == {"t1", "t2", "t3"}


def test_verified_when_affected_improves_and_holdout_generalizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _spec(tmp_path)
    target = _ScriptedTarget(GOOD)
    monkeypatch.setattr(spec, "build_target", lambda name, agent_config=None: target)
    report = _report({"t1": (False, 0.0), "t2": (False, 0.0), "t3": (True, 1.0), "t8": (False, 0.0)})

    result = verify_candidate(_candidate(["t1", "t2"]), report, spec, _tasks(), target_name="fake")

    assert result["status"] == "verified", result
    assert result["ok"] is True
    assert result["delta"] == 1.0
    assert result["no_regression"] is True
    assert result["holdout_missing"] is False
    assert result["groups"]["affected"]["task_ids"] == ["t1", "t2"]
    assert result["groups"]["regression"]["task_ids"] == ["t3"]
    assert result["groups"]["holdout"]["task_ids"] == ["t8"]
    assert result["groups"]["holdout"]["delta"] == 1.0


def test_rejected_when_holdout_regresses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(tmp_path)
    target = _ScriptedTarget({**GOOD, "t8": ""})
    monkeypatch.setattr(spec, "build_target", lambda name, agent_config=None: target)
    report = _report({"t1": (False, 0.0), "t8": (True, 1.0)})

    result = verify_candidate(_candidate(["t1"]), report, spec, _tasks(), target_name="fake")

    assert result["status"] == "rejected", result
    assert result["ok"] is False
    assert result["groups"]["holdout"]["regressions"] == ["t8"]
    assert "留出集" in result["detail"]


def test_rejected_when_regression_task_drops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(tmp_path)
    target = _ScriptedTarget({**GOOD, "t3": ""})
    monkeypatch.setattr(spec, "build_target", lambda name, agent_config=None: target)
    report = _report({"t1": (False, 0.0), "t3": (True, 1.0), "t8": (False, 0.0)})

    result = verify_candidate(_candidate(["t1"]), report, spec, _tasks(), target_name="fake")

    assert result["status"] == "rejected", result
    assert result["groups"]["regression"]["regressions"] == ["t3"]
    assert "t3" in result["detail"]


def test_weak_when_delta_below_threshold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(tmp_path)
    target = _ScriptedTarget({**GOOD, "t1": "", "t2": ""})
    monkeypatch.setattr(spec, "build_target", lambda name, agent_config=None: target)
    report = _report({"t1": (False, 0.0), "t2": (False, 0.0), "t8": (False, 0.0)})

    result = verify_candidate(_candidate(["t1", "t2"]), report, spec, _tasks(), target_name="fake")

    assert result["status"] == "weak", result
    assert result["ok"] is False
    assert result["delta"] == 0.0
    assert "未达到门槛" in result["detail"]


def test_weak_reports_holdout_missing_without_holdout_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _spec(tmp_path)
    target = _ScriptedTarget({"t1": "关键结论"})
    monkeypatch.setattr(spec, "build_target", lambda name, agent_config=None: target)
    report = _report({"t1": (False, 0.0)})

    result = verify_candidate(
        _candidate(["t1"]), report, spec, _tasks(count=3, holdout=False), target_name="fake"
    )

    assert result["status"] == "weak", result
    assert result["holdout_missing"] is True
    assert result["groups"]["holdout"]["task_ids"] == []
    assert "holdout_missing" in result["detail"]


def test_max_holdout_zero_disables_generalization_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _spec(tmp_path)
    target = _ScriptedTarget(GOOD)
    monkeypatch.setattr(spec, "build_target", lambda name, agent_config=None: target)
    report = _report({"t1": (False, 0.0), "t8": (False, 0.0)})

    result = verify_candidate(
        _candidate(["t1"]), report, spec, _tasks(), target_name="fake",
        overrides={"max_holdout": 0},
    )

    assert result["groups"]["holdout"]["task_ids"] == []
    assert result["status"] == "weak", result
    assert result["holdout_missing"] is True


def test_holdout_tasks_never_enter_affected_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _spec(tmp_path)
    target = _ScriptedTarget(GOOD)
    monkeypatch.setattr(spec, "build_target", lambda name, agent_config=None: target)
    report = _report({f"t{i}": (False, 0.0) for i in range(1, 9)})
    candidate = _candidate(["t8"])

    result = verify_candidate(candidate, report, spec, _tasks(), target_name="fake")

    assert "t8" not in result["groups"]["affected"]["task_ids"], result
    assert result["groups"]["holdout"]["task_ids"] == ["t8"]
    assert result["status"] == "verified", result


def test_verify_unsupported_when_nothing_rerunnable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _spec(tmp_path)
    target = _ScriptedTarget(GOOD)
    monkeypatch.setattr(spec, "build_target", lambda name, agent_config=None: target)
    report = {
        "tasks": {"t1": {"passed": False, "score": 0.0, "skipped": True, "skip_reason": "no trace"}}
    }

    result = verify_candidate(_candidate(["t1"]), report, spec, _tasks(count=3, holdout=False), target_name="fake")

    assert result["status"] == "unsupported", result
    assert "no affected tasks" in result["detail"]
