from __future__ import annotations

from dataclasses import replace
from typing import Any

from evolva.config import AgentConfig
from evolva.connectors.base import Capabilities, RunRequest, TargetAdapter, Trajectory
from evolva.connectors.http_json import request_template_supports_overlay
from evolva.eval.harness import EvalHarness
from evolva.project.manifest import ProjectSpec

_HTTP_JSON_KINDS = {"http_json", "http-custom", "json_http", "rest"}
_HTTP_KINDS = {"http_openai", "process_http"} | _HTTP_JSON_KINDS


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


def select_affected_tasks(
    candidate: dict[str, Any],
    report: dict[str, Any],
    tasks: list[dict[str, Any]],
    *,
    max_tasks: int,
) -> tuple[list[str], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Pick the report-backed tasks a candidate can affect.

    Evidence tasks come first, then any failed tasks from the report. Raises
    ``ValueError`` with a user-facing message when nothing can be rerun.
    """
    report_tasks = report.get("tasks") or {}
    task_by_id = {str(task.get("id", "unnamed")): task for task in tasks if isinstance(task, dict)}
    affected = [str(row.get("task", "")) for row in candidate.get("evidence") or [] if row.get("task")]
    if not affected:
        affected = [
            task_id
            for task_id, result in report_tasks.items()
            if isinstance(result, dict) and not result.get("passed") and not result.get("skipped")
        ]
    affected = [
        task_id
        for task_id in dict.fromkeys(affected)
        if task_id in task_by_id and task_id in report_tasks
    ][:max_tasks]
    if not affected:
        raise ValueError("no affected tasks to rerun")

    before: dict[str, dict[str, Any]] = {}
    for task_id in affected:
        result = report_tasks.get(task_id) or {}
        if result.get("skipped"):
            continue
        before[task_id] = {"score": float(result.get("score") or 0.0), "passed": bool(result.get("passed"))}
    if not before:
        raise ValueError("affected tasks were all skipped")
    return affected, task_by_id, before


def _run_evaluation(
    spec: ProjectSpec,
    task_by_id: dict[str, dict[str, Any]],
    affected: list[str],
    before: dict[str, dict[str, Any]],
    *,
    target_name: str,
    overlay: str = "",
    candidate_id: str = "",
) -> dict[str, Any]:
    """Run affected tasks against a target, optionally with an ephemeral overlay."""
    inner: TargetAdapter | None = None
    rows: list[dict[str, Any]] = []
    try:
        inner = spec.build_target(target_name)
        target: TargetAdapter = PromptOverlayTarget(inner, overlay) if overlay else inner
        harness = EvalHarness(AgentConfig(root=spec.root), target=target)
        for task_id in affected:
            prior = before[task_id]
            result = harness.run_task(task_by_id[task_id])
            rows.append(
                {
                    "task_id": task_id,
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

    before_avg = sum(row["before_score"] for row in rows) / len(rows)
    after_avg = sum(row["after_score"] for row in rows) / len(rows)
    regressions = [row["task_id"] for row in rows if row["before_passed"] and not row["after_passed"]]
    no_regression = not regressions
    improved = after_avg > before_avg + 1e-9
    kept = abs(after_avg - before_avg) <= 1e-9
    return {
        "candidate_id": candidate_id,
        "status": "completed",
        "before_avg": before_avg,
        "after_avg": after_avg,
        "delta": after_avg - before_avg,
        "tasks": rows,
        "regressions": regressions,
        "no_regression": no_regression,
        "improved": improved,
        "kept": kept,
        "ok": no_regression and (improved or kept),
    }


def verify_candidate(
    candidate: dict[str, Any],
    report: dict[str, Any],
    spec: ProjectSpec,
    tasks: list[dict[str, Any]],
    *,
    target_name: str,
    max_tasks: int = 5,
    extra_overlay: str = "",
) -> dict[str, Any]:
    """Shadow-rerun affected tasks with the candidate guidance overlaid.

    ``extra_overlay`` appends retrieved experience lessons for RAG ablations;
    the call itself is still read-only: project files are never modified.
    """
    candidate_id = str(candidate.get("id") or "")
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

    try:
        affected, task_by_id, before = select_affected_tasks(candidate, report, tasks, max_tasks=max_tasks)
    except ValueError as exc:
        return {"candidate_id": candidate_id, "status": "unsupported", "ok": False, "detail": str(exc)}

    raw = _run_evaluation(
        spec,
        task_by_id,
        affected,
        before,
        target_name=target_name,
        overlay=overlay,
        candidate_id=candidate_id,
    )
    if raw["status"] == "error":
        return {"candidate_id": candidate_id, "status": "error", "ok": False, "detail": raw["detail"], "tasks": raw["tasks"]}

    if raw["ok"]:
        status = "verified"
        detail = "shadow rerun kept or improved scores with no regressions"
    else:
        status = "rejected"
        regressions = raw["regressions"]
        detail = f"shadow rerun regressed: {', '.join(regressions)}" if regressions else "shadow rerun lowered the average score"
    return {
        "candidate_id": candidate_id,
        "status": status,
        "ok": raw["ok"],
        "detail": detail,
        "before_avg": round(raw["before_avg"], 6),
        "after_avg": round(raw["after_avg"], 6),
        "delta": round(raw["delta"], 6),
        "tasks": raw["tasks"],
        "overlay": overlay,
    }


def evaluate_after_apply(
    candidate: dict[str, Any],
    report: dict[str, Any],
    spec: ProjectSpec,
    tasks: list[dict[str, Any]],
    *,
    target_name: str,
    max_tasks: int = 10,
) -> dict[str, Any]:
    """Rerun affected tasks against the real files, with no prompt overlay."""
    candidate_id = str(candidate.get("id") or "")
    if spec.targets.get(target_name) is None:
        return {
            "candidate_id": candidate_id,
            "status": "error",
            "ok": False,
            "mode": "write_back",
            "detail": f"unknown target: {target_name}",
        }
    try:
        affected, task_by_id, before = select_affected_tasks(candidate, report, tasks, max_tasks=max_tasks)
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
        affected,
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

    ok = raw["ok"]
    if raw["delta"] == 0:
        detail = "after-apply rerun shows no score change; confirm the target was reloaded"
    elif ok:
        detail = "after-apply rerun improved scores with no regressions"
    else:
        regressions = raw["regressions"]
        detail = f"after-apply rerun regressed: {', '.join(regressions)}" if regressions else "after-apply rerun lowered the average score"
    return {
        "candidate_id": candidate_id,
        "status": "completed",
        "mode": "write_back",
        "ok": ok,
        "detail": detail,
        "target_name": target_name,
        "before_avg": round(raw["before_avg"], 6),
        "after_avg": round(raw["after_avg"], 6),
        "delta": round(raw["delta"], 6),
        "tasks": raw["tasks"],
        "regressions": raw["regressions"],
    }


def _normalize_extra(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    body = "\n".join(f"- {line.lstrip('-').strip()}" if not line.startswith("-") else line for line in lines)
    return "EASE retrieved lessons (experience library):\n" + body


def _has_overlay(messages: list[dict[str, Any]], overlay: str) -> bool:
    return bool(messages) and messages[0].get("role") == "system" and overlay in str(messages[0].get("content", ""))
