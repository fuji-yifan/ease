from __future__ import annotations

from pathlib import Path

import pytest

from evolva.config import AgentConfig
from evolva.eval.harness import EvalHarness, EvalResult, combine_trial_results


def _trial(passed: bool, score: float, *, check: str = "contains:ok") -> EvalResult:
    report = {
        "score": score,
        "passed": passed,
        "dimensions": {},
        "checks": [
            {"name": check, "passed": passed},
            {"name": "duration", "passed": True},
        ],
    }
    return EvalResult(
        id="t1",
        passed=passed,
        score=score,
        checks={check: passed, "duration": True},
        answer="ok" if passed else "nope",
        score_report=report,
        tool_logs=[f"TOOL answer check={passed}"],
        duration_ms=100,
        model="echo",
        usage={"input_tokens": 1, "output_tokens": 2},
        estimated_cost_usd=0.001,
        metrics={"task_success": passed, "tool_call_count": 1},
    )


def test_combine_trials_flags_flaky_and_keeps_first_failure_evidence() -> None:
    trials = [
        _trial(True, 1.0),
        _trial(False, 0.5, check="contains:missing"),
        _trial(True, 1.0),
    ]
    combined = combine_trial_results(trials)

    assert combined.passed is False  # all trials must pass
    assert combined.trial_passed == 2
    assert combined.trial_total == 3
    assert combined.flaky is True
    assert combined.score == pytest.approx(round((1.0 + 0.5 + 1.0) / 3, 4))
    assert combined.checks == {"contains:missing": False, "duration": True}
    assert combined.score_report == trials[1].score_report
    assert combined.answer == "nope"
    assert combined.metrics["flaky"] is True
    assert combined.metrics["trial_pass_rate"] == pytest.approx(2 / 3, abs=1e-4)
    assert combined.usage["input_tokens"] == 3
    assert combined.usage["output_tokens"] == 6
    assert combined.estimated_cost_usd == pytest.approx(0.003)
    assert len(combined.trials) == 3


def test_combine_trials_all_passed_is_stable() -> None:
    combined = combine_trial_results([_trial(True, 1.0), _trial(True, 1.0)])

    assert combined.passed is True
    assert combined.flaky is False
    assert combined.trial_passed == 2
    assert combined.trial_total == 2
    assert combined.metrics["task_success"] is True
    assert combined.metrics["score_std"] == 0.0


def test_report_payload_and_summary_expose_trial_fields(tmp_path: Path) -> None:
    class Capabilities:
        def to_dict(self) -> dict:
            return {"protocol": "stub"}

    class StubTarget:
        kind = "stub"

        def capabilities(self) -> Capabilities:
            return Capabilities()

    harness = EvalHarness(
        AgentConfig(root=tmp_path, eval_results_dir=tmp_path / "results"),
        target=StubTarget(),  # type: ignore[arg-type]
    )
    combined = combine_trial_results([_trial(True, 1.0), _trial(False, 0.5)])
    payload = harness.report_payload([combined], name="unit")

    task = payload["tasks"]["t1"]
    assert task["passed"] is False
    assert task["flaky"] is True
    assert task["pass_rate"] == 0.5
    assert task["score_avg"] == pytest.approx(0.75)
    assert task["score_std"] == pytest.approx(0.25)
    assert len(task["trials"]) == 2
    assert payload["summary"]["flaky_tasks"] == 1
    assert payload["summary"]["trial_pass_rate"] == 0.5
