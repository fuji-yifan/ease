"""Immutable taskset snapshots and deterministic version diffs.

Taskset ``.jsonl`` files stay the editing source; runs bind to a snapshot so
editing, renaming, or deleting the file later cannot change what a run means.
"""

from __future__ import annotations

import difflib
import hashlib
import json
from pathlib import Path
from typing import Any

from evolva.project.taskset_gen import parse_jsonl_text
from evolva.web.store import Store


def content_hash(raw: str | bytes) -> str:
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    return hashlib.sha256(data).hexdigest()


def read_taskset_text(path: str | Path) -> str:
    return Path(path).expanduser().read_bytes().decode("utf-8")


def read_taskset(path: str | Path) -> tuple[str, str]:
    """Return ``(content, content_hash)`` from a single byte read."""
    raw = Path(path).expanduser().read_bytes()
    return raw.decode("utf-8"), content_hash(raw)


def record_version(
    store: Store,
    *,
    project_id: str,
    taskset_name: str,
    content: str,
    source: str,
    content_hash_value: str = "",
) -> tuple[dict[str, Any], bool]:
    tasks, _errors = parse_jsonl_text(content)
    row, created = store.record_taskset_version(
        project_id=project_id,
        taskset_name=taskset_name,
        content=content,
        content_hash=content_hash_value or content_hash(content),
        task_count=len(tasks),
        source=source,
    )
    return row, created


def task_identity(task: dict[str, Any], position: int) -> str:
    raw = task.get("id")
    text = str(raw).strip() if raw is not None else ""
    return text or f"__unnamed_{position}"


def _indexed(tasks: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], list[str], list[str]]:
    """Index by identity (last wins, matching report semantics) in first-seen order."""
    index: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    duplicates: list[str] = []
    for position, task in enumerate(tasks):
        identity = task_identity(task, position)
        if identity in index and not identity.startswith("__unnamed_"):
            duplicates.append(identity)
        else:
            order.append(identity)
        index[identity] = task
    return index, order, sorted(set(duplicates))


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _changed_fields(left: dict[str, Any], right: dict[str, Any]) -> list[str]:
    keys = set(left) | set(right)
    return sorted(
        key for key in keys if _canonical(left.get(key)) != _canonical(right.get(key))
    )


def render_task_diff(from_task: dict[str, Any] | None, to_task: dict[str, Any] | None) -> str:
    left = [] if from_task is None else json.dumps(from_task, ensure_ascii=False, sort_keys=True, indent=2).splitlines()
    right = [] if to_task is None else json.dumps(to_task, ensure_ascii=False, sort_keys=True, indent=2).splitlines()
    if left == right:
        return ""
    lines = difflib.unified_diff(left, right, fromfile="from", tofile="to", lineterm="")
    return "\n".join(lines)


def diff_tasks(from_tasks: list[dict[str, Any]], to_tasks: list[dict[str, Any]]) -> dict[str, Any]:
    old_index, old_order, old_dupes = _indexed(from_tasks)
    new_index, new_order, new_dupes = _indexed(to_tasks)
    summary = {
        "added": 0,
        "removed": 0,
        "changed": 0,
        "unchanged": 0,
        "from_total": len(from_tasks),
        "to_total": len(to_tasks),
    }
    entries: list[dict[str, Any]] = []
    for identity in new_order:
        new_task = new_index[identity]
        if identity not in old_index:
            summary["added"] += 1
            entries.append(
                {
                    "id": identity,
                    "status": "added",
                    "changed_fields": ["*"],
                    "from": None,
                    "to": new_task,
                    "diff": render_task_diff(None, new_task),
                }
            )
            continue
        old_task = old_index[identity]
        fields = _changed_fields(old_task, new_task)
        if fields:
            summary["changed"] += 1
            entries.append(
                {
                    "id": identity,
                    "status": "changed",
                    "changed_fields": fields,
                    "from": old_task,
                    "to": new_task,
                    "diff": render_task_diff(old_task, new_task),
                }
            )
        else:
            summary["unchanged"] += 1
            entries.append(
                {
                    "id": identity,
                    "status": "unchanged",
                    "changed_fields": [],
                    "from": old_task,
                    "to": new_task,
                    "diff": "",
                }
            )
    seen: set[str] = set()
    for identity in old_order:
        if identity in new_index or identity in seen:
            continue
        seen.add(identity)
        summary["removed"] += 1
        entries.append(
            {
                "id": identity,
                "status": "removed",
                "changed_fields": ["*"],
                "from": old_index[identity],
                "to": None,
                "diff": render_task_diff(old_index[identity], None),
            }
        )
    return {
        "summary": summary,
        "duplicate_ids": sorted(set(old_dupes) | set(new_dupes)),
        "tasks": entries,
    }
