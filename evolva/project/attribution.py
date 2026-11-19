"""Deterministic badcase attribution.

Failed eval tasks are attributed to one of a small set of causes so the UI can
say *where* to look next: the task data, the rubric config, the target's
capabilities, the tool/chain execution, or the model output itself. Rules are
purely structural — no model calls — so results are reproducible and
unit-testable.
"""

from __future__ import annotations

from typing import Any

VERSION = 1
CATEGORIES = ("dataset", "rubric", "model", "chain", "target_capability", "unknown")
MODEL_DIMENSIONS = {"correctness", "quality", "safety", "grounding"}
CHAIN_DIMENSIONS = {
    "tool_use",
    "tool_selection",
    "tool_usage",
    "trace",
    "workflow",
    "verification",
    "artifact",
    "efficiency",
    "latency",
    "retrieval",
    "observability",
    "memory",
    "context",
}
TOOL_ERROR_MARKERS = ("ok=False", "Tool error", "Traceback", "Policy denied", "tool_failed")


def _get(result: Any, key: str, default: Any = None) -> Any:
    if isinstance(result, dict):
        return result.get(key, default)
    return getattr(result, key, default)


def _checks(result: Any) -> list[dict[str, Any]]:
    report = _get(result, "score_report") or {}
    checks = report.get("checks") if isinstance(report, dict) else None
    if not isinstance(checks, list):
        return []
    return [check for check in checks if isinstance(check, dict)]


def _has_execution_input(task: dict[str, Any]) -> bool:
    for key in ("input", "turns", "probe", "tool"):
        if key in task and task.get(key) not in (None, "", []):
            return True
    return False


def _has_assertions(task: dict[str, Any], checks: list[dict[str, Any]]) -> bool:
    if checks:
        return True
    for key in task:
        if key.startswith("expected_") or key.startswith("forbidden_") or key.startswith("max_"):
            return True
    return bool(task.get("scorers") or task.get("command_checks"))


def _tool_markers(tool_logs: list[str]) -> list[str]:
    text = "\n".join(tool_logs or [])
    return [marker for marker in TOOL_ERROR_MARKERS if marker in text]


def _signals(
    task: dict[str, Any],
    result: Any,
    *,
    duplicate: bool,
) -> dict[str, Any]:
    checks = _checks(result)
    scored = [check for check in checks if not check.get("skipped")]
    failed = [check for check in scored if not check.get("passed")]
    metrics = dict(_get(result, "metrics") or {})
    tool_logs = list(_get(result, "tool_logs") or [])
    usage = dict(_get(result, "usage") or {})
    dimensions = sorted({str(check.get("dimension") or "") for check in failed if check.get("dimension")})
    return {
        "failed_checks": [str(check.get("name") or "") for check in failed],
        "dimensions": dimensions,
        "skipped": bool(_get(result, "skipped", False)),
        "skip_reason": str(_get(result, "skip_reason", "") or ""),
        "failed_tool_count": int(metrics.get("failed_tool_count") or 0),
        "stopped_by_limit": bool(metrics.get("stopped_by_limit")),
        "tool_error_markers": _tool_markers(tool_logs),
        "has_execution_input": _has_execution_input(task),
        "has_assertions": _has_assertions(task, checks),
        "duplicate_id": duplicate,
        "usage": usage,
        "model": str(_get(result, "model", "") or ""),
        "duration_ms": int(_get(result, "duration_ms", 0) or 0),
        "answer_empty": not str(_get(result, "answer", "") or "").strip(),
        "scored_checks": len(scored),
        "failed_checks_count": len(failed),
    }


def _verdict(category: str, confidence: float, rule: str, reasons: list[str], signals: dict[str, Any]) -> dict[str, Any]:
    return {
        "category": category,
        "confidence": confidence,
        "rule": rule,
        "reasons": reasons,
        "signals": signals,
    }


def attribute_task(
    task: dict[str, Any],
    result: Any,
    *,
    duplicate_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Classify a single eval task result by its most actionable cause."""
    task = task or {}
    task_id = str(task.get("id") or _get(result, "id", "") or "")
    duplicate = bool(duplicate_ids and task_id in duplicate_ids)
    signals = _signals(task, result, duplicate=duplicate)

    if _get(result, "passed", False) and not signals["skipped"]:
        return _verdict("", 1.0, "R_PASSED", ["task passed"], signals)

    checks = _checks(result)
    scored = [check for check in checks if not check.get("skipped")]
    failed = [check for check in scored if not check.get("passed")]
    all_skipped = bool(checks) and not scored

    if not signals["has_execution_input"]:
        return _verdict(
            "dataset",
            0.95,
            "R_DATASET_NO_INPUT",
            ["task has no input/turns/probe/tool to execute"],
            signals,
        )
    if duplicate:
        return _verdict(
            "dataset",
            0.9,
            "R_DATASET_DUPLICATE_ID",
            ["task id appears more than once in the taskset"],
            signals,
        )
    if not signals["skipped"] and not signals["has_assertions"]:
        return _verdict(
            "dataset",
            0.7,
            "R_DATASET_NO_ASSERTIONS",
            ["task failed without any assertion to explain it"],
            signals,
        )

    if any(
        str(check.get("name") or "").startswith(("scorer_registered:", "rubric:"))
        or str(check.get("dimension") or "") == "config"
        for check in failed
    ):
        return _verdict(
            "rubric",
            0.95,
            "R_RUBRIC_CONFIG",
            ["rubric or scorer configuration is invalid"],
            signals,
        )

    if signals["skipped"] and not failed or all_skipped:
        return _verdict(
            "target_capability",
            0.92,
            "R_TARGET_CAPABILITY",
            [signals["skip_reason"] or "task was skipped because the target lacks the capability"],
            signals,
        )

    chain_hits = sorted(set(signals["dimensions"]) & CHAIN_DIMENSIONS)
    if chain_hits or signals["failed_tool_count"] or signals["stopped_by_limit"] or signals["tool_error_markers"]:
        reasons: list[str] = []
        if chain_hits:
            reasons.append("failed dimensions: " + ", ".join(chain_hits))
        if signals["failed_tool_count"]:
            reasons.append(f"{signals['failed_tool_count']} failed tool result(s)")
        if signals["stopped_by_limit"]:
            reasons.append("agent stopped by its step/action limit")
        if signals["tool_error_markers"]:
            reasons.append("tool errors: " + ", ".join(signals["tool_error_markers"]))
        return _verdict("chain", 0.85 if chain_hits else 0.75, "R_CHAIN", reasons, signals)

    if signals["dimensions"] and set(signals["dimensions"]).issubset(MODEL_DIMENSIONS):
        usage = signals["usage"] or {}
        ran_model = bool(
            usage.get("input_tokens")
            or usage.get("prompt_tokens")
            or usage.get("output_tokens")
            or usage.get("completion_tokens")
            or not signals["answer_empty"]
        )
        return _verdict(
            "model",
            0.8 if ran_model else 0.6,
            "R_MODEL",
            ["answer-level dimensions failed: " + ", ".join(signals["dimensions"])],
            signals,
        )

    return _verdict("unknown", 0.3, "R_UNKNOWN", ["no deterministic rule matched"], signals)


def attribute_report(report: dict[str, Any], tasks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Attribute every task in a report payload and aggregate the counts."""
    task_defs = {str(task.get("id", "")): task for task in (tasks or []) if isinstance(task, dict)}
    ids = [str(task.get("id", "")) for task in (tasks or []) if isinstance(task, dict)]
    duplicates = {task_id for task_id in ids if ids.count(task_id) > 1}
    entries = report.get("tasks") or {}

    by_category = {category: 0 for category in CATEGORIES}
    attributed: dict[str, dict[str, Any]] = {}
    failed = 0
    skipped = 0
    for task_id, result in entries.items():
        task = task_defs.get(str(task_id), {"id": task_id})
        verdict = attribute_task(task, result, duplicate_ids=duplicates if duplicates else None)
        attributed[str(task_id)] = verdict
        if verdict["category"]:
            failed += 1
            by_category[verdict["category"]] = by_category.get(verdict["category"], 0) + 1
        if result.get("skipped"):
            skipped += 1

    return {
        "version": VERSION,
        "summary": {
            "total": len(entries),
            "failed": failed,
            "skipped": skipped,
            "unknown": by_category.get("unknown", 0),
            "by_category": by_category,
        },
        "tasks": attributed,
    }
