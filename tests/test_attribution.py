from __future__ import annotations

from evolva.project.attribution import attribute_report, attribute_task


def _task(**overrides):
    base = {"id": "t1", "input": "hi", "expected_contains": ["ok"]}
    base.update(overrides)
    return base


def _result(**overrides):
    base = {
        "id": "t1",
        "passed": False,
        "score": 0.0,
        "skipped": False,
        "skip_reason": "",
        "answer": "answer",
        "score_report": {"checks": [], "dimensions": {}},
        "metrics": {},
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "tool_logs": [],
        "duration_ms": 100,
        "model": "demo",
    }
    base.update(overrides)
    return base


def _check(name, passed, dimension="correctness", skipped=False, skip_reason=""):
    return {
        "name": name,
        "passed": passed,
        "dimension": dimension,
        "skipped": skipped,
        "skip_reason": skip_reason,
    }


def test_passed_task_has_no_category():
    verdict = attribute_task(_task(), _result(passed=True, score=1.0))

    assert verdict["category"] == ""
    assert verdict["rule"] == "R_PASSED"


def test_dataset_missing_execution_input():
    verdict = attribute_task({"id": "t1"}, _result())

    assert verdict["category"] == "dataset"
    assert verdict["rule"] == "R_DATASET_NO_INPUT"


def test_dataset_duplicate_task_ids():
    verdict = attribute_task(_task(), _result(), duplicate_ids={"t1"})

    assert verdict["category"] == "dataset"
    assert verdict["rule"] == "R_DATASET_DUPLICATE_ID"


def test_dataset_failure_without_assertions():
    verdict = attribute_task({"id": "t1", "input": "hi"}, _result(answer=""))

    assert verdict["category"] == "dataset"
    assert verdict["rule"] == "R_DATASET_NO_ASSERTIONS"
    assert verdict["signals"]["has_assertions"] is False


def test_rubric_config_failure():
    verdict = attribute_task(
        _task(),
        _result(score_report={"checks": [_check("rubric:config", False, "config")]}),
    )

    assert verdict["category"] == "rubric"
    assert verdict["rule"] == "R_RUBRIC_CONFIG"


def test_target_capability_when_skipped():
    verdict = attribute_task(
        _task(),
        _result(skipped=True, skip_reason="target has no trace support"),
    )

    assert verdict["category"] == "target_capability"
    assert verdict["signals"]["skip_reason"] == "target has no trace support"


def test_all_checks_skipped_is_target_capability():
    verdict = attribute_task(
        _task(),
        _result(score_report={"checks": [_check("trace_event", False, "trace", skipped=True, skip_reason="no trace")]}),
    )

    assert verdict["category"] == "target_capability"


def test_partial_skips_do_not_mask_real_failures():
    verdict = attribute_task(
        _task(),
        _result(
            skipped=True,
            score_report={
                "checks": [
                    _check("trace_event", False, "trace", skipped=True, skip_reason="no trace"),
                    _check("no_tool_error", False, "tool_use"),
                ]
            },
        ),
    )

    assert verdict["category"] == "chain"
    assert verdict["rule"] == "R_CHAIN"


def test_chain_tool_failure_and_stopped_by_limit():
    verdict = attribute_task(
        _task(),
        _result(
            score_report={"checks": [_check("no_tool_error", False, "tool_use")]},
            metrics={"failed_tool_count": 2, "stopped_by_limit": True},
            tool_logs=["TOOL search ok=False"],
        ),
    )

    assert verdict["category"] == "chain"
    reasons = " ".join(verdict["reasons"])
    assert "tool_use" in reasons
    assert "2 failed tool result" in reasons
    assert "limit" in reasons


def test_model_correctness_failure():
    verdict = attribute_task(
        _task(),
        _result(score_report={"checks": [_check("contains:ok", False, "correctness")]}),
    )

    assert verdict["category"] == "model"
    assert verdict["rule"] == "R_MODEL"


def test_chain_precedence_over_model():
    verdict = attribute_task(
        _task(),
        _result(
            score_report={
                "checks": [
                    _check("contains:ok", False, "correctness"),
                    _check("no_tool_error", False, "tool_use"),
                ]
            }
        ),
    )

    assert verdict["category"] == "chain"


def test_unknown_fallback():
    verdict = attribute_task(
        _task(),
        _result(score_report={"checks": [_check("weird", False, "novel_dimension")]}),
    )

    assert verdict["category"] == "unknown"
    assert verdict["rule"] == "R_UNKNOWN"


def test_attribute_report_aggregates_and_backfills_legacy_report():
    report = {
        "tasks": {
            "a": _result(id="a", passed=True, score=1.0),
            "b": _result(id="b", score_report={"checks": [_check("contains:ok", False, "correctness")]}),
            "c": _result(id="c", skipped=True, skip_reason="unsupported"),
        }
    }
    tasks = [{"id": "a", "input": "hi"}, {"id": "b", "input": "hi"}, {"id": "c", "input": "hi"}]

    attribution = attribute_report(report, tasks)

    assert attribution["summary"]["total"] == 3
    assert attribution["summary"]["failed"] == 2
    assert attribution["summary"]["skipped"] == 1
    assert attribution["summary"]["by_category"] == {
        "dataset": 0,
        "rubric": 0,
        "model": 1,
        "chain": 0,
        "target_capability": 1,
        "unknown": 0,
    }
    assert attribution["tasks"]["a"]["category"] == ""
    assert attribution["tasks"]["b"]["category"] == "model"
    assert attribution["tasks"]["c"]["category"] == "target_capability"


def test_attribute_report_detects_duplicate_task_ids():
    report = {"tasks": {"dup": _result(id="dup", score_report={"checks": [_check("x", False, "correctness")]})}}
    tasks = [{"id": "dup", "input": "one"}, {"id": "dup", "input": "two"}]

    attribution = attribute_report(report, tasks)

    assert attribution["tasks"]["dup"]["category"] == "dataset"
    assert attribution["tasks"]["dup"]["rule"] == "R_DATASET_DUPLICATE_ID"
