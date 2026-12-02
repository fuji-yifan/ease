from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from evolva.project.advisor import build_suggestions, load_suggestions, retrieve_lessons, write_suggestions
from evolva.project.outbox import export_candidate as export_candidate_to_outbox
from evolva.project.scanner import is_writeback_supported
from evolva.project.verifier import verify_candidate as verify_candidate_shadow
from evolva.project.writer import (
    WriteBackError,
    apply_plan,
    build_apply_plan,
    rollback_snapshot,
    write_snapshot,
)
from evolva.storage import file_lock
from evolva.web.store import Store
from evolva.web.targets import spec_with_store_targets
from evolva.web.worker import load_tasks


def merge_history(store: Store, project_id: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach candidate status, verification, and related experience to suggestions."""
    merged_items: list[dict[str, Any]] = []
    for item in items:
        merged = dict(item)
        record = store.get_candidate(str(item.get("id") or ""))
        merged["status"] = record["status"] if record else "proposed"
        merged["verification"] = record["verification"] if record else {}
        merged["project_id"] = str(record["project_id"]) if record else project_id
        merged["related_experience"] = store.search_experience(
            project_id, f"{item.get('title', '')} {item.get('guidance', '')}", limit=3
        )
        merged_items.append(merged)
    return merged_items


def suggestions_for_run(store: Store, run: dict[str, Any], *, refresh: bool = False) -> list[dict[str, Any]]:
    """Return cached suggestions or regenerate them from the run report."""
    report_path = str(run["report_path"])
    if not refresh:
        cached = load_suggestions(report_path)
        if cached is not None:
            return merge_history(store, str(run["project_id"]), cached)
    project = store.get_project(str(run["project_id"]))
    if project is None:
        raise ValueError(f"project not found: {run['project_id']}")
    spec = spec_with_store_targets(store, project)
    tasks = load_tasks(run["taskset_path"])
    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    lessons = retrieve_lessons(store, str(run["project_id"]), report, tasks)
    items = write_suggestions(report_path, report, spec=spec, tasks=tasks, lessons=lessons)
    store.upsert_candidates(run_id=str(run["id"]), project_id=str(run["project_id"]), candidates=items)
    return merge_history(store, str(run["project_id"]), items)


def verify_candidate_by_id(
    store: Store,
    candidate_id: str,
    *,
    max_tasks: int | None = 3,
    extra_overlay: str = "",
    persist: bool = True,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Shadow-rerun one candidate and optionally persist its verification."""
    candidate = store.get_candidate(candidate_id)
    if candidate is None:
        raise KeyError(candidate_id)
    run = store.get_run(str(candidate["run_id"]))
    project = store.get_project(str(candidate["project_id"]))
    if run is None or project is None:
        raise ValueError("candidate has no run or project")
    spec = spec_with_store_targets(store, project)
    tasks = load_tasks(run["taskset_path"])
    report = json.loads(Path(run["report_path"]).read_text(encoding="utf-8"))
    target_name = str(report.get("target_name") or "")
    if not target_name:
        target_row = store.get_target(str(run["target_id"]))
        target_name = str(target_row["name"]) if target_row else ""
    result = verify_candidate_shadow(
        candidate,
        report,
        spec,
        tasks,
        target_name=target_name,
        max_tasks=max_tasks,
        extra_overlay=extra_overlay,
        overrides=overrides,
    )
    if persist:
        previous = dict(candidate.get("verification") or {})
        store.set_candidate_verification(candidate_id, result)
        store.add_event(
            str(run["id"]),
            "candidate_verified",
            {"candidate_id": candidate_id, "status": result.get("status"), "ok": bool(result.get("ok"))},
        )
        if result.get("ok"):
            store.add_experience(
                project_id=str(project["id"]),
                candidate=candidate,
                verification=result,
                source_run_id=str(candidate.get("run_id") or ""),
                source_candidate_id=candidate_id,
            )
        used_ids = [
            int(item["id"])
            for item in candidate.get("used_experience") or []
            if isinstance(item, dict) and item.get("id") is not None
        ]
        verdict = str(result.get("verdict") or result.get("status") or "")
        if used_ids and verdict and str(previous.get("verdict") or "") != verdict:
            store.record_experience_usage(used_ids, success=verdict == "verified")
    return {"candidate": store.get_candidate(candidate_id), "verification": result}


def export_candidate_by_id(store: Store, clinic_home: str | Path, candidate_id: str) -> dict[str, Any]:
    """Export one candidate's diff into the clinic outbox (never the project)."""
    candidate = store.get_candidate(candidate_id)
    if candidate is None:
        raise KeyError(candidate_id)
    project = store.get_project(str(candidate["project_id"]))
    if project is None:
        raise ValueError(f"project not found: {candidate['project_id']}")
    result = export_candidate_to_outbox(candidate, clinic_home=clinic_home, project_id=str(project["id"]))
    store.set_candidate_status(candidate_id, "exported")
    store.add_experience(
        project_id=str(project["id"]),
        candidate=candidate,
        verification=candidate.get("verification"),
        source_run_id=str(candidate.get("run_id") or ""),
        source_candidate_id=candidate_id,
    )
    return result


def ensure_candidate_hashes(
    store: Store,
    candidate: dict[str, Any],
    *,
    run: dict[str, Any],
    project: dict[str, Any],
) -> dict[str, Any]:
    """Regenerate legacy candidates so they carry exact before/after hashes."""
    files = [item for item in candidate.get("files") or [] if isinstance(item, dict)]
    hashes_ready = bool(files) and all(
        item.get("before_sha256") and item.get("after_sha256") for item in files
    )
    surfaces_ready = bool(files) and all(
        is_writeback_supported(str(item.get("path") or "")) for item in files
    )
    if hashes_ready and surfaces_ready:
        return candidate
    report_path = str(run.get("report_path") or "")
    if not report_path:
        raise WriteBackError("STALE_CANDIDATE", "运行还没有报告，无法重新生成候选")
    spec = spec_with_store_targets(store, project)
    tasks = load_tasks(run["taskset_path"])
    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    items = build_suggestions(report, spec=spec, tasks=tasks)
    candidate_id = str(candidate.get("id") or "")
    match = next((item for item in items if str(item.get("id")) == candidate_id), None)
    if match is None or not match.get("files"):
        raise WriteBackError("STALE_CANDIDATE", "候选内容已变化，请重新运行评测")
    if not all(item.get("after_sha256") for item in match["files"]):
        raise WriteBackError("UNSUPPORTED_NEWLINES", "候选文件使用了不支持写回的换行风格")
    updated = store.update_candidate_payload(candidate_id, match)
    return updated or candidate


def apply_candidate_by_id(
    store: Store,
    clinic_home: str | Path,
    candidate_id: str,
    *,
    confirm: bool,
) -> dict[str, Any]:
    """Write a verified candidate back to the project's declared surfaces."""
    if not confirm:
        raise WriteBackError("CONFIRMATION_REQUIRED", "写回源码需要显式确认", status_code=400)
    candidate = store.get_candidate(candidate_id)
    if candidate is None:
        raise KeyError(candidate_id)
    run = store.get_run(str(candidate.get("run_id") or ""))
    project = store.get_project(str(candidate.get("project_id") or ""))
    if run is None or project is None:
        raise WriteBackError("STALE_CANDIDATE", "候选缺少运行或项目记录")

    lock_path = _changes_dir(clinic_home, str(project["id"])) / ".write.lock"
    with file_lock(lock_path):
        candidate = store.get_candidate(candidate_id)
        if candidate is None:
            raise KeyError(candidate_id)
        if candidate["status"] != "verified":
            raise WriteBackError(
                "CANDIDATE_NOT_VERIFIED",
                f"只有验证通过的候选才能写回（当前 {candidate['status']}）",
            )
        candidate = ensure_candidate_hashes(store, candidate, run=run, project=project)
        claimed = store.claim_candidate_apply(candidate_id)
        if claimed is None:
            raise WriteBackError("APPLY_IN_PROGRESS", "候选正在被写回")

        try:
            spec = spec_with_store_targets(store, project)
            plan = build_apply_plan(spec, candidate)
        except WriteBackError:
            store.finish_candidate_apply(candidate_id, "verified")
            raise
        except Exception as exc:  # noqa: BLE001 - candidate returns to verified
            store.finish_candidate_apply(candidate_id, "verified")
            raise WriteBackError("WRITE_FAILED", str(exc), status_code=500) from exc

        target_row = store.get_target(str(run["target_id"]))
        target_name = str((target_row or {}).get("name") or "")
        lifecycle = str((target_row or {}).get("lifecycle") or "")
        external = lifecycle == "external"
        warning = (
            "外部目标不会自动重启；请重新构建/重启目标后，在本页点击「重新评测」，否则分数仍反映旧进程。"
            if external
            else ""
        )
        initial_eval: dict[str, Any] = (
            {
                "status": "pending_reload",
                "mode": "write_back",
                "detail": "外部目标不会自动重启；重新构建/重启后点击「重新评测」。",
            }
            if external
            else {"status": "pending"}
        )
        change_id = f"chg_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        snapshot_dir = _changes_dir(clinic_home, str(project["id"])) / change_id
        store.create_change(
            change_id=change_id,
            project_id=str(project["id"]),
            run_id=str(run["id"]),
            candidate_id=candidate_id,
            candidate_title=str(candidate.get("title") or ""),
            target_name=target_name,
            target_lifecycle=lifecycle,
            status="applying",
            files=[item.to_payload() for item in plan.files],
            snapshot_dir=str(snapshot_dir),
            warning=warning,
        )

        try:
            snapshot = write_snapshot(plan, snapshot_dir, change_id)
            apply_plan(plan, snapshot=snapshot, snapshot_dir=snapshot_dir)
        except WriteBackError as exc:
            store.finish_candidate_apply(candidate_id, "verified")
            store.update_change(change_id, status="failed", error=str(exc))
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI as a write failure
            store.finish_candidate_apply(candidate_id, "verified")
            store.update_change(change_id, status="failed", error=str(exc))
            raise WriteBackError("WRITE_FAILED", str(exc), status_code=500) from exc

        store.update_change(
            change_id,
            status="applied",
            applied_at=_now(),
            verify_json=json.dumps(initial_eval, ensure_ascii=False),
            error="",
        )
        store.finish_candidate_apply(candidate_id, "applied")
        store.add_event(
            str(run["id"]),
            "change_applied",
            {
                "change_id": change_id,
                "candidate_id": candidate_id,
                "files": [item.rel_path for item in plan.files],
            },
        )

    return {
        "change": store.get_change(change_id),
        "candidate": store.get_candidate(candidate_id),
        "warning": warning,
        "eval": {"status": initial_eval["status"]},
    }


def rollback_change_by_id(
    store: Store,
    clinic_home: str | Path,
    change_id: str,
    *,
    confirm: bool,
    force: bool = False,
) -> dict[str, Any]:
    """Restore the exact pre-write bytes captured in the change snapshot."""
    if not confirm:
        raise WriteBackError("CONFIRMATION_REQUIRED", "回滚需要显式确认", status_code=400)
    change = store.get_change(change_id)
    if change is None:
        raise KeyError(change_id)
    project = store.get_project(str(change.get("project_id") or ""))
    if project is None:
        raise WriteBackError("PROJECT_NOT_FOUND", "变更所属项目不存在", status_code=404)
    if change["status"] not in {"applied", "conflict"}:
        raise WriteBackError("ROLLBACK_NOT_APPLIED", f"当前状态不可回滚：{change['status']}")

    lock_path = _changes_dir(clinic_home, str(project["id"])) / ".write.lock"
    with file_lock(lock_path):
        change = store.get_change(change_id)
        if change is None:
            raise KeyError(change_id)
        if change["status"] not in {"applied", "conflict"}:
            raise WriteBackError("ROLLBACK_NOT_APPLIED", f"当前状态不可回滚：{change['status']}")
        spec = spec_with_store_targets(store, project)
        try:
            result = rollback_snapshot(
                spec,
                change,
                snapshot_dir=str(change.get("snapshot_dir") or ""),
                force=force,
            )
        except WriteBackError:
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            store.update_change(change_id, status="conflict", error=str(exc))
            raise WriteBackError("ROLLBACK_CONFLICT", f"回滚失败：{exc}", status_code=409) from exc

        if not result.ok:
            detail = "；".join(result.conflicts + result.errors)
            store.update_change(change_id, status="conflict", error=detail)
            raise WriteBackError(
                "ROLLBACK_CONFLICT",
                "文件在写回后被修改，拒绝回滚",
                detail={"conflicts": result.conflicts, "errors": result.errors},
            )

        eval_state = change.get("eval") or {}
        if eval_state.get("status") in {"pending", "pending_reload", "running"}:
            store.set_change_verification(
                change_id,
                {**eval_state, "status": "cancelled", "detail": "rolled back"},
            )
        store.update_change(change_id, status="rolled_back", rolled_back_at=_now(), error="")
        stored = store.get_candidate(str(change["candidate_id"]))
        if stored is not None and stored["status"] in {"applying", "applied"}:
            store.finish_candidate_apply(str(change["candidate_id"]), "verified")
        store.add_event(
            str(change.get("run_id") or ""),
            "change_rolled_back",
            {"change_id": change_id, "candidate_id": change["candidate_id"], "files": result.restored},
        )

    return {"change": store.get_change(change_id), "candidate": store.get_candidate(str(change["candidate_id"]))}


def reevaluate_change_by_id(store: Store, change_id: str) -> dict[str, Any]:
    """Re-run the after-apply evaluation, e.g. after an external target reload."""
    change = store.get_change(change_id)
    if change is None:
        raise KeyError(change_id)
    if change["status"] != "applied":
        raise WriteBackError("CHANGE_NOT_APPLIED", f"当前状态不可评测：{change['status']}")
    eval_state = change.get("eval") or {}
    if eval_state.get("status") in {"pending", "running"}:
        raise WriteBackError("EVAL_IN_PROGRESS", "写回后评测正在进行")
    store.set_change_verification(
        change_id,
        {
            "status": "running",
            "mode": "write_back",
            "target_name": str(change.get("target_name") or ""),
            "trigger": "manual",
            "started_at": _now(),
        },
    )
    return {"change": store.get_change(change_id), "eval": {"status": "running"}}


def list_project_changes(
    store: Store,
    project_id: str,
    *,
    status: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List a project's changes without inline diffs (kept for the detail view)."""
    rows = store.list_changes(project_id=project_id, status=status, limit=limit)
    return [_change_summary(row) for row in rows]


def get_change_detail(store: Store, change_id: str) -> dict[str, Any]:
    change = store.get_change(change_id)
    if change is None:
        raise KeyError(change_id)
    return change


def experience_ablation(store: Store, run_id: str, *, max_tasks: int = 3) -> dict[str, Any]:
    """Compare shadow reruns with and without the retrieved experience library.

    For every candidate of the run, the affected tasks are rerun twice: once with
    the candidate guidance only, and once with related experience lessons appended.
    The ablation is read-only and does not persist verification state.
    """
    run = store.get_run(run_id)
    if run is None:
        raise KeyError(run_id)
    if not run["report_path"]:
        raise ValueError(f"run has no report yet: {run['status']}")
    candidates = [
        item
        for item in store.list_candidates(run_id=run_id)
        if item.get("status") != "dismissed"
    ]
    rows: list[dict[str, Any]] = []
    for candidate in candidates:
        query = f"{candidate.get('title', '')} {candidate.get('guidance', '')}"
        lessons = store.search_experience(str(run["project_id"]), query, limit=3)
        extra = "\n".join(f"- {item['lesson']}" for item in lessons if item.get("lesson"))
        without = verify_candidate_by_id(store, str(candidate["id"]), max_tasks=max_tasks, persist=False)
        with_exp = (
            verify_candidate_by_id(
                store,
                str(candidate["id"]),
                max_tasks=max_tasks,
                extra_overlay=extra,
                persist=False,
            )
            if extra
            else without
        )
        if extra and lessons:
            store.record_experience_usage(
                [int(item["id"]) for item in lessons],
                success=bool(with_exp.get("verification", {}).get("ok")),
            )
        rows.append(
            {
                "candidate_id": candidate["id"],
                "title": candidate.get("title", ""),
                "category": candidate.get("category", ""),
                "related_experience": len(lessons),
                "without_experience": _verification_summary(without),
                "with_experience": _verification_summary(with_exp),
            }
        )
    return {
        "run_id": run_id,
        "project_id": run["project_id"],
        "candidates": rows,
        "summary": _ablation_summary(rows),
    }


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _safe_id(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", value) or "project"


def _changes_dir(clinic_home: str | Path, project_id: str) -> Path:
    return Path(clinic_home).expanduser().resolve() / "projects" / _safe_id(project_id) / "changes"


def _change_summary(change: dict[str, Any]) -> dict[str, Any]:
    files = [
        {key: value for key, value in item.items() if key != "diff"}
        for item in change.get("files") or []
        if isinstance(item, dict)
    ]
    return {**change, "files": files}


def _verification_summary(payload: dict[str, Any]) -> dict[str, Any]:
    verification = payload.get("verification") or {}
    return {
        "status": str(verification.get("status") or ""),
        "ok": bool(verification.get("ok")),
        "before_avg": verification.get("before_avg"),
        "after_avg": verification.get("after_avg"),
        "delta": verification.get("delta"),
    }


def _ablation_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def _rate(key: str) -> dict[str, Any]:
        items = [row for row in rows if row[key]["status"] in {"verified", "rejected"}]
        verified = sum(1 for row in items if row[key]["status"] == "verified")
        return {
            "candidates": len(items),
            "verified": verified,
            "rate": round(verified / len(items), 3) if items else 0.0,
        }

    with_stats = _rate("with_experience")
    without_stats = _rate("without_experience")
    return {
        "with_experience": with_stats,
        "without_experience": without_stats,
        "verified_rate_delta": round(with_stats["rate"] - without_stats["rate"], 3),
    }
