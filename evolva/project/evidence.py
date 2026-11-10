from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class EvidenceItem:
    """One normalized signal extracted from an eval report."""

    id: str
    source: str
    category: str
    summary: str
    refs: list[str] = field(default_factory=list)
    weight: float = 0.7
    task_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "category": self.category,
            "summary": self.summary,
            "refs": list(self.refs),
            "weight": self.weight,
            "task_id": self.task_id,
        }


@dataclass
class TaskEvidence:
    """Per-task view of a report, with raw check details preserved."""

    task_id: str
    status: str
    score: float
    duration_ms: int
    skipped: bool
    skip_reason: str
    failed_checks: list[dict[str, Any]] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "score": self.score,
            "duration_ms": self.duration_ms,
            "skipped": self.skipped,
            "skip_reason": self.skip_reason,
            "failed_checks": [item.get("name", "") for item in self.failed_checks],
            "dimensions": sorted({str(item.get("dimension", "")) for item in self.failed_checks if item.get("dimension")}),
        }


@dataclass
class EvidenceBundle:
    """Vendor-neutral evidence extracted from a report.

    This is the decoupling seam between EASE and Evolva's DreamEngine:
    EASE produces an EvidenceBundle without needing an EvolvaAgent, and any
    downstream hypothesis generator (deterministic advisor, DreamEngine, or an
    LLM) can consume it via ``dream_evidence()``.
    """

    run_id: str = ""
    project_id: str = ""
    target: dict[str, Any] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)
    tasks: list[TaskEvidence] = field(default_factory=list)
    items: list[EvidenceItem] = field(default_factory=list)

    def failed_tasks(self) -> list[TaskEvidence]:
        return [item for item in self.tasks if item.status == "failed"]

    def skipped_tasks(self) -> list[TaskEvidence]:
        return [item for item in self.tasks if item.skipped]

    def passed_tasks(self) -> list[TaskEvidence]:
        return [item for item in self.tasks if item.status == "passed"]

    def dream_evidence(self) -> list[dict[str, Any]]:
        """Shape items like ``evolva.agent.dream.DreamEvidence`` dicts."""
        return [item.to_dict() for item in self.items]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "run_id": self.run_id,
            "project_id": self.project_id,
            "target": dict(self.target),
            "summary": dict(self.summary),
            "tasks": [item.to_dict() for item in self.tasks],
            "items": [item.to_dict() for item in self.items],
        }


def build_evidence_bundle(
    report: dict[str, Any],
    *,
    run_id: str = "",
    project_id: str = "",
) -> EvidenceBundle:
    """Normalize a report payload into an EvidenceBundle (deterministic, read-only)."""
    tasks: list[TaskEvidence] = []
    items: list[EvidenceItem] = []
    for task_id, result in (report.get("tasks") or {}).items():
        if not isinstance(result, dict):
            continue
        task_id = str(task_id)
        checks = [item for item in ((result.get("score_report") or {}).get("checks") or []) if isinstance(item, dict)]
        failed = [item for item in checks if not item.get("passed") and not item.get("skipped")]
        skipped = bool(result.get("skipped"))
        passed = bool(result.get("passed")) and not skipped
        status = "skipped" if skipped else ("passed" if passed else "failed")
        tasks.append(
            TaskEvidence(
                task_id=task_id,
                status=status,
                score=float(result.get("score") or 0.0),
                duration_ms=int(result.get("duration_ms") or 0),
                skipped=skipped,
                skip_reason=str(result.get("skip_reason") or ""),
                failed_checks=failed,
                metrics=dict(result.get("metrics") or {}),
            )
        )
        for check in failed:
            name = str(check.get("name", "check"))
            dimension = str(check.get("dimension", "correctness"))
            items.append(
                EvidenceItem(
                    id=f"ev_{task_id}:{name}",
                    source="eval",
                    category=dimension,
                    summary=f"{task_id} failed {name}",
                    refs=[task_id, name],
                    weight=max(0.1, min(1.0, float(check.get("weight", 1.0) or 1.0))),
                    task_id=task_id,
                )
            )
        if skipped:
            reason = str(result.get("skip_reason") or "not applicable")
            items.append(
                EvidenceItem(
                    id=f"ev_{task_id}:skipped",
                    source="capability",
                    category="capability",
                    summary=f"{task_id} skipped: {reason}",
                    refs=[task_id, reason],
                    weight=0.6,
                    task_id=task_id,
                )
            )
    return EvidenceBundle(
        run_id=run_id,
        project_id=project_id,
        target=dict(report.get("target") or {}),
        summary=dict(report.get("summary") or {}),
        tasks=tasks,
        items=_dedupe_items(items),
    )


def _dedupe_items(items: list[EvidenceItem]) -> list[EvidenceItem]:
    seen: set[str] = set()
    out: list[EvidenceItem] = []
    for item in items:
        if item.id in seen:
            continue
        seen.add(item.id)
        out.append(item)
    return out
