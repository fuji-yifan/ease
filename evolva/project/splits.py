from __future__ import annotations

import hashlib
from typing import Any

HOLDOUT_TAG = "split:holdout"
DEV_TAG = "split:dev"
AUTO_HOLDOUT_BUCKETS = 5  # sha256(task_id) % 5 == 0 -> 20% holdout
AUTO_HOLDOUT_MIN_TASKS = 8


def task_tags(task: Any) -> set[str]:
    if not isinstance(task, dict):
        return set()
    raw = task.get("tags")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return set()
    return {str(item) for item in raw if str(item).strip()}


def task_id(task: Any) -> str:
    if not isinstance(task, dict):
        return ""
    return str(task.get("id") or "")


def explicit_split(task: Any) -> str:
    """Return 'holdout'/'dev' when the task carries an explicit split tag."""
    tags = task_tags(task)
    if HOLDOUT_TAG in tags:
        return "holdout"
    if DEV_TAG in tags:
        return "dev"
    return ""


def _hash_bucket(task_id_value: str) -> int:
    digest = hashlib.sha256(task_id_value.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % AUTO_HOLDOUT_BUCKETS


def resolve_splits(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Resolve dev/holdout membership with explicit tags taking precedence.

    Explicit tags win when any task declares one; otherwise tasks >=8 are split
    deterministically by sha256(task_id) so repeated runs keep the same holdout.
    """
    valid = [task for task in tasks or [] if isinstance(task, dict) and task_id(task)]
    explicit = [task for task in valid if explicit_split(task)]
    if explicit:
        holdout = {task_id(task) for task in explicit if explicit_split(task) == "holdout"}
        dev = {task_id(task) for task in valid} - holdout
        return {"mode": "explicit", "holdout": holdout, "dev": dev, "task_count": len(valid)}
    if len(valid) < AUTO_HOLDOUT_MIN_TASKS:
        return {"mode": "none", "holdout": set(), "dev": {task_id(task) for task in valid}, "task_count": len(valid)}
    holdout = {task_id(task) for task in valid if _hash_bucket(task_id(task)) == 0}
    dev = {task_id(task) for task in valid} - holdout
    return {"mode": "auto", "holdout": holdout, "dev": dev, "task_count": len(valid)}


def resolve_holdout_ids(tasks: list[dict[str, Any]]) -> set[str]:
    return set(resolve_splits(tasks)["holdout"])


def stable_hash_key(task_id_value: str) -> str:
    """Order tasks deterministically without exposing their ids in the report."""
    return hashlib.sha256(str(task_id_value).encode("utf-8")).hexdigest()
