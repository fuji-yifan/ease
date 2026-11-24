"""Immutable snapshots and deterministic diffs for experience entries.

The ``experience`` table stays the editing source; each recorded edit adds an
append-only ``experience_version`` row so later edits, merges, or restores can
never rewrite what a past lesson said. Only the user-editable fields take part
in the snapshot; derived counters (usage/success) and evidence are excluded so
diffs stay readable.
"""

from __future__ import annotations

import difflib
import hashlib
import json
from typing import Any

# Fields that participate in a snapshot. Must overlap the editable set in
# ``Store.update_experience`` so a restore can be expressed as a plain update.
SNAPSHOT_FIELDS: tuple[str, ...] = (
    "title",
    "lesson",
    "category",
    "kind",
    "status",
    "tags",
    "confidence",
    "applicability",
    "scope",
)

_SOURCE_LABELS: dict[str, str] = {
    "create": "创建",
    "update": "编辑",
    "merge": "合并",
    "restore": "恢复",
}


def source_label(source: str) -> str:
    return _SOURCE_LABELS.get(source, source)


def experience_snapshot(item: dict[str, Any]) -> dict[str, Any]:
    """Extract the user-editable fields of an experience row into a snapshot."""
    return {field: item.get(field) for field in SNAPSHOT_FIELDS}


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def content_hash(snapshot: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(snapshot).encode("utf-8")).hexdigest()


def snapshots_equivalent(left: dict[str, Any] | None, right: dict[str, Any] | None) -> bool:
    if left is None or right is None:
        return left is right
    return content_hash(left) == content_hash(right)


def changed_fields(left: dict[str, Any] | None, right: dict[str, Any] | None) -> list[str]:
    """Field names whose value differs between two snapshots (order stable)."""
    keys = list(dict.fromkeys([*SNAPSHOT_FIELDS]))
    if left is None:
        return keys if right is not None else []
    if right is None:
        return keys
    return [key for key in keys if _canonical(left.get(key)) != _canonical(right.get(key))]


def _field_label(field: str) -> str:
    return {
        "title": "标题",
        "lesson": "经验教训",
        "category": "类别",
        "kind": "类型",
        "status": "状态",
        "tags": "标签",
        "confidence": "置信度",
        "applicability": "适用条件",
        "scope": "作用域",
    }.get(field, field)


def field_diff(from_snapshot: dict[str, Any] | None, to_snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Per-field old/new values for the changed fields between two snapshots."""
    entries = []
    for field in changed_fields(from_snapshot, to_snapshot):
        entries.append(
            {
                "field": field,
                "label": _field_label(field),
                "from": None if from_snapshot is None else from_snapshot.get(field),
                "to": None if to_snapshot is None else to_snapshot.get(field),
            }
        )
    return {"summary": {"changed_fields": [e["field"] for e in entries]}, "fields": entries}


def _render_json_diff(label: str, from_snapshot: dict[str, Any] | None, to_snapshot: dict[str, Any] | None) -> str:
    left = _snapshot_lines(from_snapshot)
    right = _snapshot_lines(to_snapshot)
    if left == right:
        return ""
    diff = difflib.unified_diff(left, right, fromfile=f"{label} (旧)", tofile=f"{label} (新)", lineterm="")
    return "\n".join(line for line in diff if not line.startswith("--- ") and not line.startswith("+++ "))


def _snapshot_lines(snapshot: dict[str, Any] | None) -> list[str]:
    if snapshot is None:
        return []
    return json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2).splitlines()


def render_diff(from_snapshot: dict[str, Any] | None, to_snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Combined diff: per-field changes plus a line-level unified diff."""
    field_data = field_diff(from_snapshot, to_snapshot)
    return {
        **field_data,
        "unified": _render_json_diff("经验", from_snapshot, to_snapshot),
    }