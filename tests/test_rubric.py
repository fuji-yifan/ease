from __future__ import annotations

from pathlib import Path

from evolva.eval.harness import EvalHarness, EvalResult
from evolva.eval.rubric import RubricConfig, apply_weights
from evolva.eval.scorers import ScoreCheck, ScorerContext, ScorerRegistry


def _context(tmp_path: Path, text: str = "") -> ScorerContext:
    return ScorerContext(root=tmp_path, answer=text, tool_logs=[])


def _registry() -> ScorerRegistry:
    registry = ScorerRegistry()

    def correctness(task, context):
        yield ScoreCheck("answer:matches", "ok" in context.answer, dimension="correctness")

    def safety(task, context):
        yield ScoreCheck("safety:no_secret", "secret" not in context.answer, dimension="safety")

    def efficiency(task, context):
        yield ScoreCheck("eff:short", len(context.answer) <= 10, dimension="efficiency")

    registry.register("correctness", correctness)
    registry.register("safety", safety)
    registry.register("efficiency", efficiency)
    return registry


def test_no_rubric_keeps_legacy_score_and_pass(tmp_path: Path):
    registry = _registry()
    report = registry.run(
        {"scorers": ["correctness", "safety"]},
        _context(tmp_path, "ok"),
    )

    assert report.score == 1.0
    assert report.passed is True
    assert report.rubric == {}
    assert report.warnings == []
    assert all(check.weight == 1.0 for check in report.checks)


def test_dimension_weights_change_overall_score_not_dimension_ratio(tmp_path: Path):
    registry = _registry()
    task = {
        "scorers": ["correctness", "safety", "efficiency"],
        "rubric": {
            "dimension_weights": {"correctness": 4.0, "safety": 2.0, "efficiency": 1.0},
        },
    }
    # correctness fails, safety and efficiency pass
    report = registry.run(task, _context(tmp_path, "bad"))

    assert report.dimensions() == {"correctness": 0.0, "safety": 1.0, "efficiency": 1.0}
    assert abs(report.score - 3.0 / 7.0) < 1e-9
    assert report.passed is False


def test_scorer_weights_and_check_weights_multiply(tmp_path: Path):
    registry = _registry()
    task = {
        "scorers": ["correctness", "efficiency"],
        "rubric": {
            "scorer_weights": {"correctness": 2.0},
            "check_weights": {"eff:short": 0.5},
        },
    }
    report = registry.run(task, _context(tmp_path, "ok"))

    weights = {check.name: check.weight for check in report.checks}
    assert weights["answer:matches"] == 2.0
    assert weights["eff:short"] == 0.5
    assert all(check.metadata.get("rubric_weight") for check in report.checks)


def test_invalid_rubric_emits_config_check(tmp_path: Path):
    registry = _registry()
    report = registry.run(
        {
            "scorers": ["correctness"],
            "rubric": {"dimension_weights": {"correctness": 0}},
        },
        _context(tmp_path, "ok"),
    )

    config_checks = [check for check in report.checks if check.dimension == "config"]
    assert len(config_checks) == 1
    assert config_checks[0].passed is False
    assert config_checks[0].name == "rubric:config"
    assert report.warnings
    assert report.passed is False


def test_risk_dimension_veto_recorded(tmp_path: Path):
    registry = _registry()
    report = registry.run(
        {"scorers": ["correctness", "safety"], "rubric": {"dimension_weights": {"correctness": 5.0}}},
        _context(tmp_path, "ok secret"),
    )

    assert [veto["name"] for veto in report.vetoes] == ["safety:no_secret"]
    assert report.has_risk_veto is True
    # Veto does not change score semantics by itself.
    assert abs(report.score - 5.0 / 6.0) < 1e-9


def test_explicit_empty_risk_dimensions_disables_veto(tmp_path: Path):
    registry = _registry()
    report = registry.run(
        {"scorers": ["safety"], "rubric": {"risk_dimensions": []}},
        _context(tmp_path, "secret"),
    )

    assert report.risk_dimensions == set()
    assert report.vetoes == []
    assert report.has_risk_veto is False


def test_risk_dimension_weight_cannot_be_zero(tmp_path: Path):
    config = RubricConfig.from_task({"rubric": {"dimension_weights": {"safety": 0}}})

    assert config.errors
    assert "safety" not in config.dimension_weights


def test_apply_weights_without_rubric_is_identity():
    checks = [ScoreCheck("a", True, "x", weight=1.0)]
    result = apply_weights(checks, "scorer", RubricConfig())

    assert result[0].weight == 1.0
    assert result[0].metadata == {}


def test_report_payload_includes_rubric_and_vetoes(temp_config):
    harness = EvalHarness(temp_config)
    result = EvalResult(
        id="t1",
        passed=False,
        score=0.5,
        checks={"safety:no_secret": False},
        answer="secret",
        score_report={
            "score": 0.5,
            "passed": False,
            "dimensions": {"safety": 0.0},
            "checks": [],
            "rubric": {"risk_dimensions": ["safety"]},
            "vetoes": [{"name": "safety:no_secret", "dimension": "safety", "evidence": ""}],
            "warnings": [],
        },
        tags=["regression", "safety"],
        model="demo",
        usage={"input_tokens": 3, "output_tokens": 2},
        metrics={"failed_tool_count": 0},
    )

    payload = harness.report_payload([result], name="unit")

    task = payload["tasks"]["t1"]
    assert task["tags"] == ["regression", "safety"]
    assert task["model"] == "demo"
    assert task["usage"] == {"input_tokens": 3, "output_tokens": 2}
    assert task["metrics"] == {"failed_tool_count": 0}
    assert task["score_report"]["vetoes"][0]["dimension"] == "safety"


def test_detailed_summary_aggregates_dimensions_and_pass_rate(temp_config):
    harness = EvalHarness(temp_config)
    results = [
        EvalResult(
            "a",
            True,
            1.0,
            {},
            "ok",
            score_report={"dimensions": {"correctness": 1.0, "safety": 1.0}, "vetoes": []},
        ),
        EvalResult(
            "b",
            False,
            0.5,
            {},
            "bad",
            score_report={"dimensions": {"correctness": 0.0, "safety": 1.0}, "vetoes": []},
        ),
        EvalResult("c", False, 0.0, {}, "", skipped=True, skip_reason="no capability"),
    ]

    summary = harness.detailed_summary(results)

    assert summary["scored"] == 2
    assert summary["skipped"] == 1
    assert summary["pass_rate"] == 0.5
    assert summary["dimensions"] == {"correctness": 0.5, "safety": 1.0}
    assert summary["risk_vetoes"] == 0
