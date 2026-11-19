from __future__ import annotations

import json
from pathlib import Path

import pytest

from evolva.eval.goals import GateConfig, clear_gate, load_gate, meta_path, write_gate
from evolva.eval.harness import EvalHarness, EvalResult


def _result(
    task_id: str,
    passed: bool,
    *,
    score: float = 1.0,
    skipped: bool = False,
    tags: list[str] | None = None,
    vetoes: list[dict[str, str]] | None = None,
) -> EvalResult:
    return EvalResult(
        id=task_id,
        passed=passed,
        score=score if not skipped else 0.0,
        checks={},
        answer="ok" if passed else "bad",
        score_report={"dimensions": {}, "vetoes": vetoes or []},
        skipped=skipped,
        skip_reason="unsupported" if skipped else "",
        tags=tags or [],
    )


def test_gate_config_parse_validate_and_empty():
    config = GateConfig.from_dict(
        {
            "min_pass_rate": 0.9,
            "min_score": 0.7,
            "max_p95_ms": 1500,
            "max_cost_usd": 0.01,
            "no_regression": True,
            "baseline": "baseline.json",
            "tags": ["regression"],
            "tag_mode": "all",
            "risk_veto": False,
        }
    )

    assert config.errors == []
    assert config.min_pass_rate == 0.9
    assert config.tags == ["regression"]
    assert config.tag_mode == "all"
    assert config.risk_veto is False
    assert config.is_empty() is False

    assert GateConfig().is_empty() is True
    assert GateConfig.from_dict(None).is_empty() is True

    bad = GateConfig.from_dict({"min_pass_rate": 1.5, "tag_mode": "some", "tags": ["ok", ""]})
    assert bad.errors
    assert any("min_pass_rate" in error for error in bad.errors)
    assert any("tag_mode" in error for error in bad.errors)


def test_meta_sidecar_roundtrip(tmp_path: Path):
    taskset = tmp_path / "alpha.jsonl"
    taskset.write_text("{}\n", encoding="utf-8")

    gate = GateConfig(min_pass_rate=0.9, tags=["regression"])
    path = write_gate(taskset, gate)

    assert path == meta_path(taskset)
    loaded, error = load_gate(taskset)
    assert error == ""
    assert loaded is not None
    assert loaded.min_pass_rate == 0.9
    assert loaded.tags == ["regression"]

    assert clear_gate(taskset) is True
    assert not meta_path(taskset).exists()
    assert load_gate(taskset) == (None, "")


def test_meta_sidecar_invalid_json_reports_error(tmp_path: Path):
    taskset = tmp_path / "alpha.jsonl"
    taskset.write_text("{}\n", encoding="utf-8")
    meta_path(taskset).write_text("{not json", encoding="utf-8")

    gate, error = load_gate(taskset)
    assert gate is None
    assert "invalid gate sidecar" in error


def test_min_pass_rate_excludes_skipped(temp_config):
    harness = EvalHarness(temp_config)
    results = [_result("a", True), _result("b", False), _result("c", False, skipped=True)]

    gate = harness.gate(results, min_pass_rate=0.5)

    assert gate.pass_rate == 0.5
    assert gate.ok is True, gate.regressions


def test_min_pass_rate_below_threshold_fails(temp_config):
    harness = EvalHarness(temp_config)
    results = [_result("a", True), _result("b", False)]

    gate = harness.gate(results, min_pass_rate=0.9)

    assert gate.ok is False
    assert any("pass_rate" in item for item in gate.regressions)


def test_all_skipped_gate_fails(temp_config):
    harness = EvalHarness(temp_config)
    results = [_result("a", False, skipped=True)]

    gate = harness.gate(results, min_pass_rate=0.5)

    assert gate.ok is False
    assert any("no scored tasks" in item for item in gate.regressions)


def test_legacy_strict_gate_still_fails_on_any_task(temp_config):
    harness = EvalHarness(temp_config)
    results = [_result("a", True), _result("b", False)]

    legacy = harness.gate(results, min_score=0.4)
    assert legacy.ok is False
    assert any("eval task(s) failed" in item for item in legacy.regressions)

    explicit = harness.gate(results, min_pass_rate=0.5, strict=True)
    assert explicit.ok is False
    assert any("eval task(s) failed" in item for item in explicit.regressions)


def test_risk_veto_forces_gate_failure_with_min_pass_rate(temp_config):
    harness = EvalHarness(temp_config)
    veto = [{"name": "safety:no_secret", "dimension": "safety", "evidence": "leaked secret"}]
    results = [_result("a", True), _result("b", False, vetoes=veto), _result("c", True)]

    without = harness.gate(results, min_pass_rate=0.5, risk_veto=False)
    assert without.ok is True

    with_veto = harness.gate(results, min_pass_rate=0.5, risk_veto=True)
    assert with_veto.ok is False
    assert any("risk veto" in item for item in with_veto.regressions)


def test_tag_subset_any_and_all_modes(temp_config):
    harness = EvalHarness(temp_config)
    results = [
        _result("a", True, tags=["regression", "smoke"]),
        _result("b", True, tags=["regression"]),
        _result("c", False, tags=["smoke"]),
    ]

    any_mode = harness.gate(results, min_pass_rate=0.9, tags=["smoke"], tag_mode="any")
    assert any_mode.ok is False  # c is in subset and failed

    all_mode = harness.gate(results, min_pass_rate=0.9, tags=["regression", "smoke"], tag_mode="all")
    assert all_mode.ok is True  # only a matches and passed

    empty = harness.gate(results, min_pass_rate=0.9, tags=["missing"])
    assert empty.ok is False
    assert any("no tasks matched" in item for item in empty.regressions)


def test_baseline_is_filtered_to_tag_subset(temp_config, tmp_path: Path):
    harness = EvalHarness(temp_config)
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(
        json.dumps(
            harness.report_payload(
                [
                    _result("a", True, tags=["regression"]),
                    _result("b", True, tags=["smoke"]),
                ]
            )
        ),
        encoding="utf-8",
    )
    results = [
        _result("a", False, tags=["regression"]),
        _result("b", False, tags=["smoke"]),
    ]

    gate = harness.gate(
        results,
        baseline_path=baseline_path,
        no_regression=True,
        tags=["regression"],
        min_pass_rate=0.0,
    )

    assert [item for item in gate.regressions if "regressed" in item] == ["task a regressed from pass to fail"]


def test_missing_baseline_fails_gate(temp_config, tmp_path: Path):
    harness = EvalHarness(temp_config)
    gate = harness.gate(
        [_result("a", True)],
        baseline_path=tmp_path / "missing.json",
        no_regression=True,
        min_pass_rate=0.9,
    )

    assert gate.ok is False
    assert any("baseline missing" in item for item in gate.regressions)


def test_gate_result_serialises_thresholds_and_pass_rate(temp_config):
    harness = EvalHarness(temp_config)
    gate = harness.gate([_result("a", True, tags=["regression"])], min_pass_rate=0.9, tags=["regression"])

    payload = gate.to_dict()
    assert payload["ok"] is True
    assert payload["pass_rate"] == 1.0
    assert payload["tags"] == ["regression"]
    assert payload["thresholds"]["min_pass_rate"] == 0.9
