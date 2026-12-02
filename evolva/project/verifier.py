from __future__ import annotations

from dataclasses import replace
from typing import Any

from evolva.config import AgentConfig
from evolva.connectors.base import Capabilities, RunRequest, TargetAdapter, Trajectory
from evolva.connectors.http_json import request_template_supports_overlay
from evolva.eval.harness import EvalHarness
from evolva.eval.scorer_plugins import load_scorer_plugins
from evolva.project.manifest import ProjectSpec
from evolva.project.splits import resolve_holdout_ids, stable_hash_key, task_tags

_HTTP_JSON_KINDS = {"http_json", "http-custom", "json_http", "rest"}
_HTTP_KINDS = {"http_openai", "process_http"} | _HTTP_JSON_KINDS

# Defaults come from docs/eval-depth-and-self-evolution.md §5.2.4.
DEFAULT_VERIFICATION = {
    "min_delta": 0.02,
    "max_affected": 3,
    "max_regression": 3,
    "max_holdout": 3,
    "regression_epsilon": 0.0,
    "holdout_epsilon": 0.02,
}
_INT_SETTINGS = ("max_affected", "max_regression", "max_holdout")
_FLOAT_SETTINGS = ("min_delta", "regression_epsilon", "holdout_epsilon")


def verification_settings(
    spec: ProjectSpec,
    overrides: dict[str, Any] | None = None,
    *,
    default_max: int | None = None,
) -> dict[str, Any]:
    """Merge built-in defaults, project.yaml ``verification`` and call overrides."""
    settings = dict(DEFAULT_VERIFICATION)
    if default_max is not None:
        for key in _INT_SETTINGS:
            settings[key] = default_max
    raw = dict(getattr(spec, "verification", {}) or {})
    for key in _INT_SETTINGS:
        if key in raw:
            try:
                settings[key] = max(0, int(raw[key]))
            except (TypeError, ValueError):
                pass
    for key in _FLOAT_SETTINGS:
        if key in raw:
            try:
                settings[key] = float(raw[key])
            except (TypeError, ValueError):
                pass
    for key, value in (overrides or {}).items():
        if value is None or key not in settings:
            continue
        if key in _INT_SETTINGS:
            settings[key] = max(0, int(value))
        else:
            settings[key] = float(value)
    return settings


class PromptOverlayTarget(TargetAdapter):
    """Wrap a target and run it with an extra system prompt (shadow rerun).

    Nothing is written to the inspected project: the candidate guidance is
    injected as an ephemeral system message so before/after scores can be
    compared without touching source files.
    """

    kind = "prompt_overlay"

    def __init__(self, inner: TargetAdapter, overlay: str):
        self.inner = inner
        self.overlay = overlay.strip()

    def capabilities(self) -> Capabilities:
        return self.inner.capabilities()

    def run(self, request: RunRequest) -> Trajectory:
        messages = list(request.messages)
        if self.overlay and not _has_overlay(messages, self.overlay):
            messages.insert(0, {"role": "system", "content": self.overlay})
        metadata = dict(request.metadata)
        if self.overlay:
            # Declarative http_json targets have no free-form system slot; they
            # read this and either use "${messages}", "${overlay}" or prepend
            # it to "${prompt}".
            metadata["ease_overlay"] = self.overlay
        return self.inner.run(replace(request, messages=messages, metadata=metadata))

    def start(self) -> None:
        self.inner.start()

    def stop(self) -> None:
        self.inner.stop()

    def health(self) -> bool:
        return self.inner.health()

    def close(self) -> None:
        self.inner.close()

    @property
    def agent(self) -> Any:
        return getattr(self.inner, "agent", None)


def overlay_text(candidate: dict[str, Any]) -> str:
    """Build the ephemeral prompt overlay for a suggestion candidate."""
    lines: list[str] = []
    for line in str(candidate.get("guidance") or "").splitlines():
        text = line.strip().lstrip("-").strip()
        if text:
            lines.append(f"- {text}")
    for file in candidate.get("files") or []:
        for line in str(file.get("diff") or "").splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                text = line[1:].strip()
                if text and not text.startswith("<!--"):
                    lines.append(f"- {text}")
    if not lines:
        return ""
    body = "\n".join(dict.fromkeys(lines))
    return "EASE shadow evaluation overlay. Apply these constraints for this run:\n" + body


def select_verification_tasks(
    candidate: dict[str, Any],
    report: dict[str, Any],
    tasks: list[dict[str, Any]],
    settings: dict[str, Any],
) -> tuple[dict[str, list[str]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Pick affected / regression / holdout tasks for a three-way verification.

    Holdout tasks never enter ``affected`` (candidate evidence must not target
    them). Raises ``ValueError`` with a user-facing message when nothing can be
    rerun.
    """
    report_tasks = report.get("tasks") or {}
    task_by_id = {
        str(task.get("id", "unnamed")): task
        for task in tasks
        if isinstance(task, dict)
    }
    holdout_ids = resolve_holdout_ids(tasks)
    dev_ids = {task_id for task_id in task_by_id if task_id not in holdout_ids}

    def usable(task_id: str) -> bool:
        result = report_tasks.get(task_id)
        return task_id in task_by_id and isinstance(result, dict) and not result.get("skipped")

    evidence = [
        str(row.get("task", ""))
        for row in candidate.get("evidence") or []
        if isinstance(row, dict) and row.get("task")
    ]
    affected = [
        task_id
        for task_id in dict.fromkeys(evidence)
        if task_id in dev_ids and usable(task_id)
    ][: int(settings["max_affected"])]
    if not affected:
        failed = [
            task_id
            for task_id in dev_ids
            if usable(task_id) and not report_tasks[task_id].get("passed")
        ]
        failed.sort(key=stable_hash_key)
        affected = failed[: int(settings["max_affected"])]
    if not affected:
        raise ValueError("no affected tasks to rerun")

    affected_caps = _cap_tags(affected, task_by_id)
    regression_candidates = [
        task_id
        for task_id in dev_ids
        if task_id not in affected and usable(task_id) and bool(report_tasks[task_id].get("passed"))
    ]
    regression_candidates.sort(
        key=lambda task_id: (
            0 if _cap_tags([task_id], task_by_id) & affected_caps else 1,
            stable_hash_key(task_id),
        )
    )
    regression = regression_candidates[: int(settings["max_regression"])]

    holdout = [task_id for task_id in holdout_ids if usable(task_id)]
    holdout.sort(key=stable_hash_key)
    holdout = holdout[: int(settings["max_holdout"])]

    groups = {"affected": affected, "regression": regression, "holdout": holdout}
    before: dict[str, dict[str, Any]] = {}
    for task_id in [*affected, *regression, *holdout]:
        result = report_tasks.get(task_id) or {}
        before[task_id] = {"score": float(result.get("score") or 0.0), "passed": bool(result.get("passed"))}
    return groups, task_by_id, before


def _cap_tags(task_ids: list[str], task_by_id: dict[str, dict[str, Any]]) -> set[str]:
    tags: set[str] = set()
    for task_id in task_ids:
        for tag in task_tags(task_by_id.get(task_id)):
            if tag.startswith("cap:"):
                tags.add(tag)
    return tags


def _run_evaluation(
    spec: ProjectSpec,
    task_by_id: dict[str, dict[str, Any]],
    groups: dict[str, list[str]],
    before: dict[str, dict[str, Any]],
    *,
    target_name: str,
    overlay: str = "",
    candidate_id: str = "",
) -> dict[str, Any]:
    """Run grouped tasks once against a target, optionally with an overlay."""
    inner: TargetAdapter | None = None
    rows: list[dict[str, Any]] = []
    try:
        scorer_registry, _plugins = load_scorer_plugins(spec)
        inner = spec.build_target(target_name)
        target: TargetAdapter = PromptOverlayTarget(inner, overlay) if overlay else inner
        harness = EvalHarness(AgentConfig(root=spec.root), target=target, scorer_registry=scorer_registry)
        for group, task_ids in groups.items():
            for task_id in task_ids:
                prior = before[task_id]
                result = harness.run_task(task_by_id[task_id])
                rows.append(
                    {
                        "task_id": task_id,
                        "group": group,
                        "before_score": prior["score"],
                        "after_score": float(result.score),
                        "before_passed": prior["passed"],
                        "after_passed": bool(result.passed),
                        "skipped": bool(result.skipped),
                    }
                )
    except Exception as exc:  # noqa: BLE001 - surfaced to the UI as evaluation failure
        return {
            "candidate_id": candidate_id,
            "status": "error",
            "detail": str(exc),
            "tasks": rows,
        }
    finally:
        if inner is not None:
            inner.close()
    return {"candidate_id": candidate_id, "status": "completed", "tasks": rows}


def _group_summary(rows: list[dict[str, Any]], group: str) -> dict[str, Any]:
    group_rows = [row for row in rows if row.get("group") == group]
    scored = [row for row in group_rows if not row.get("skipped")]
    summary: dict[str, Any] = {
        "task_ids": [row["task_id"] for row in group_rows],
        "before_avg": None,
        "after_avg": None,
        "delta": None,
        "regressions": [
            row["task_id"]
            for row in group_rows
            if row["before_passed"] and (row.get("skipped") or not row["after_passed"])
        ],
    }
    if not scored:
        return summary
    before_avg = sum(row["before_score"] for row in scored) / len(scored)
    after_avg = sum(row["after_score"] for row in scored) / len(scored)
    summary["before_avg"] = round(before_avg, 6)
    summary["after_avg"] = round(after_avg, 6)
    summary["delta"] = round(after_avg - before_avg, 6)
    return summary


def _verdict_from_groups(
    groups: dict[str, dict[str, Any]], settings: dict[str, Any]
) -> tuple[str, str]:
    affected = groups["affected"]
    if affected["delta"] is None:
        return "error", "after rerun produced no scorable affected tasks"
    holdout = groups["holdout"]
    holdout_missing = not holdout["task_ids"]
    hard_regressions = affected["regressions"] + groups["regression"]["regressions"]
    holdout_delta = holdout["delta"]
    holdout_regressed = bool(holdout["regressions"]) or (
        holdout_delta is not None and holdout_delta < -float(settings["holdout_epsilon"])
    )
    if affected["delta"] < 0 or hard_regressions or (not holdout_missing and holdout_regressed):
        if hard_regressions:
            detail = f"验证回归：{', '.join(hard_regressions)}"
        elif affected["delta"] < 0:
            detail = "受影响任务平均分下降"
        else:
            detail = f"留出集回退（Δ {holdout_delta}）"
        return "rejected", detail
    if (
        affected["delta"] >= float(settings["min_delta"])
        and not holdout_missing
        and holdout_delta is not None
        and holdout_delta >= -float(settings["holdout_epsilon"])
    ):
        return "verified", "受影响任务提升，回归集与留出集未回退"
    if holdout_missing:
        return "weak", "缺少留出集，提升未获泛化证实（holdout_missing）"
    return "weak", f"受影响任务平均分提升 {affected['delta']}，未达到门槛 {settings['min_delta']}"


def _verification_payload(
    raw: dict[str, Any],
    settings: dict[str, Any],
    *,
    candidate_id: str,
) -> dict[str, Any]:
    rows = raw["tasks"]
    groups = {name: _group_summary(rows, name) for name in ("affected", "regression", "holdout")}
    verdict, detail = _verdict_from_groups(groups, settings)
    affected = groups["affected"]
    holdout_missing = not groups["holdout"]["task_ids"]
    payload: dict[str, Any] = {
        "candidate_id": candidate_id,
        "status": verdict,
        "ok": verdict == "verified",
        "verdict": verdict,
        "detail": detail,
        "before_avg": affected["before_avg"],
        "after_avg": affected["after_avg"],
        "delta": affected["delta"],
        "tasks": [
            {key: row[key] for key in ("task_id", "before_score", "after_score", "before_passed", "after_passed", "skipped")}
            for row in rows
            if row.get("group") == "affected"
        ],
        "regressions": affected["regressions"],
        "groups": groups,
        "holdout_missing": holdout_missing,
        "settings": {
            "min_delta": settings["min_delta"],
            "max_affected": settings["max_affected"],
            "max_regression": settings["max_regression"],
            "max_holdout": settings["max_holdout"],
            "holdout_epsilon": settings["holdout_epsilon"],
        },
        "no_regression": not (affected["regressions"] or groups["regression"]["regressions"]),
        "improved": (affected["delta"] or 0.0) > 0,
        "kept": affected["delta"] is not None and abs(affected["delta"]) <= 1e-9,
    }
    return payload


def verify_candidate(
    candidate: dict[str, Any],
    report: dict[str, Any],
    spec: ProjectSpec,
    tasks: list[dict[str, Any]],
    *,
    target_name: str,
    max_tasks: int | None = None,
    extra_overlay: str = "",
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Shadow-rerun affected/regression/holdout tasks with the guidance overlaid.

    ``extra_overlay`` appends retrieved experience lessons for RAG ablations;
    the call itself is still read-only: project files are never modified.
    """
    candidate_id = str(candidate.get("id") or "")
    merged_overrides = dict(overrides or {})
    if max_tasks is not None:
        merged_overrides.setdefault("max_affected", max_tasks)
    overlay = overlay_text(candidate)
    if extra_overlay.strip():
        overlay = f"{overlay}\n\n{_normalize_extra(extra_overlay)}" if overlay else _normalize_extra(extra_overlay)
    if not overlay:
        return {"candidate_id": candidate_id, "status": "unsupported", "ok": False, "detail": "candidate has no guidance or diff"}
    target_spec = spec.targets.get(target_name)
    if target_spec is None:
        return {"candidate_id": candidate_id, "status": "error", "ok": False, "detail": f"unknown target: {target_name}"}
    target_kind = target_spec.type.lower()
    if target_kind not in _HTTP_KINDS:
        return {
            "candidate_id": candidate_id,
            "status": "unsupported",
            "ok": False,
            "detail": f"shadow rerun supports {sorted(_HTTP_KINDS)}, got {target_spec.type}",
        }
    if target_kind in _HTTP_JSON_KINDS and not request_template_supports_overlay(target_spec.config.get("request")):
        return {
            "candidate_id": candidate_id,
            "status": "unsupported",
            "ok": False,
            "detail": (
                "shadow rerun cannot inject guidance: http_json request template needs "
                "${prompt}, ${messages} or ${overlay}"
            ),
        }

    settings = verification_settings(spec, merged_overrides)
    try:
        groups, task_by_id, before = select_verification_tasks(candidate, report, tasks, settings)
    except ValueError as exc:
        return {"candidate_id": candidate_id, "status": "unsupported", "ok": False, "detail": str(exc)}

    raw = _run_evaluation(
        spec,
        task_by_id,
        groups,
        before,
        target_name=target_name,
        overlay=overlay,
        candidate_id=candidate_id,
    )
    if raw["status"] == "error":
        return {"candidate_id": candidate_id, "status": "error", "ok": False, "detail": raw["detail"], "tasks": raw["tasks"]}

    payload = _verification_payload(raw, settings, candidate_id=candidate_id)
    payload["overlay"] = overlay
    return payload


def evaluate_after_apply(
    candidate: dict[str, Any],
    report: dict[str, Any],
    spec: ProjectSpec,
    tasks: list[dict[str, Any]],
    *,
    target_name: str,
    max_tasks: int = 10,
) -> dict[str, Any]:
    """Rerun affected/regression/holdout tasks against the real files."""
    candidate_id = str(candidate.get("id") or "")
    if spec.targets.get(target_name) is None:
        return {
            "candidate_id": candidate_id,
            "status": "error",
            "ok": False,
            "mode": "write_back",
            "detail": f"unknown target: {target_name}",
        }
    settings = verification_settings(spec, {"max_affected": max_tasks}, default_max=max_tasks)
    try:
        groups, task_by_id, before = select_verification_tasks(candidate, report, tasks, settings)
    except ValueError as exc:
        return {
            "candidate_id": candidate_id,
            "status": "unsupported",
            "ok": False,
            "mode": "write_back",
            "detail": str(exc),
        }

    raw = _run_evaluation(
        spec,
        task_by_id,
        groups,
        before,
        target_name=target_name,
        overlay="",
        candidate_id=candidate_id,
    )
    if raw["status"] == "error":
        return {
            "candidate_id": candidate_id,
            "status": "error",
            "ok": False,
            "mode": "write_back",
            "detail": raw["detail"],
            "tasks": raw["tasks"],
        }

    payload = _verification_payload(raw, settings, candidate_id=candidate_id)
    verdict = str(payload["verdict"])
    ok = verdict == "verified"
    if verdict == "verified":
        detail = "after-apply rerun improved scores without regressions"
    elif verdict == "rejected":
        detail = f"写回后复评未通过：{payload['detail']}"
    elif verdict == "weak" and payload["holdout_missing"]:
        detail = "写回后复评缺少留出集，提升未获泛化证实"
    else:
        detail = f"写回后复评未达提升门槛：{payload['detail']}"
    return {
        "candidate_id": candidate_id,
        "status": "completed",
        "mode": "write_back",
        "ok": ok,
        "degraded": verdict != "verified",
        "verdict": verdict,
        "detail": detail,
        "target_name": target_name,
        "before_avg": payload["before_avg"],
        "after_avg": payload["after_avg"],
        "delta": payload["delta"],
        "tasks": payload["tasks"],
        "regressions": payload["regressions"],
        "groups": payload["groups"],
        "holdout_missing": payload["holdout_missing"],
        "settings": payload["settings"],
    }


def _normalize_extra(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    body = "\n".join(f"- {line.lstrip('-').strip()}" if not line.startswith("-") else line for line in lines)
    return "EASE retrieved lessons (experience library):\n" + body


def _has_overlay(messages: list[dict[str, Any]], overlay: str) -> bool:
    return bool(messages) and messages[0].get("role") == "system" and overlay in str(messages[0].get("content", ""))
