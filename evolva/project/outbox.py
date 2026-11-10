from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]+")


def outbox_dir(clinic_home: str | Path, project_id: str) -> Path:
    """Return the EASE-side outbox for a project (never the project itself)."""
    return Path(clinic_home).expanduser().resolve() / "projects" / _safe(project_id) / "outbox"


def export_candidate(candidate: dict[str, Any], *, clinic_home: str | Path, project_id: str) -> dict[str, Any]:
    """Write a candidate's diff and preview into the EASE outbox.

    The inspected project is never touched; paths inside ``files[].path`` are
    only references used to build the patch.
    """
    target_dir = outbox_dir(clinic_home, project_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    candidate_id = _safe(str(candidate.get("id") or "candidate"))
    diff = "\n".join(
        str(item.get("diff") or "") for item in candidate.get("files") or [] if item.get("diff")
    )
    if diff and not diff.endswith("\n"):
        diff += "\n"
    diff_path = target_dir / f"{candidate_id}.diff"
    preview_path = target_dir / f"{candidate_id}.md"
    if diff:
        diff_path.write_text(diff, encoding="utf-8")
    elif diff_path.exists():
        diff_path.unlink()
    preview_path.write_text(_render_markdown(candidate, diff_path if diff else None), encoding="utf-8")
    return {
        "candidate_id": candidate.get("id"),
        "diff_path": str(diff_path) if diff else "",
        "preview_path": str(preview_path),
        "has_diff": bool(diff),
        "outbox": str(target_dir),
        "writes_back": False,
    }


def _render_markdown(candidate: dict[str, Any], diff_path: Path | None) -> str:
    lines = [
        f"# {candidate.get('title', 'EASE suggestion')}",
        "",
        f"- id: `{candidate.get('id', '')}`",
        f"- category: `{candidate.get('category', '')}`",
        f"- risk: `{candidate.get('risk', '')}`",
        f"- confidence: `{candidate.get('confidence', '')}`",
        "- writes_back: `false`",
        "",
        "## Why",
        "",
        str(candidate.get("rationale") or ""),
        "",
        "## Guidance",
        "",
        str(candidate.get("guidance") or ""),
        "",
        "## Evidence",
        "",
    ]
    for row in candidate.get("evidence") or []:
        lines.append(f"- task `{row.get('task', '')}` · check `{row.get('check', '')}` · expected `{row.get('expected', '')}`")
    if diff_path is not None:
        lines.extend(["", "## Diff", "", f"Applied patch file: `{diff_path}`", ""])
    else:
        lines.extend(["", "No diff was generated for this candidate (guidance-only).", ""])
    return "\n".join(lines)


def _safe(value: str) -> str:
    cleaned = _SAFE_ID.sub("_", value).strip("._")
    return cleaned or "candidate"
