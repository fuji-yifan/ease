"""Taskset-level evaluation goals (CI gates).

Goals live in a sidecar next to the taskset so they travel with the file and
work equally well from the CLI and the web UI. Sidecar naming keeps the
existing ``*.jsonl`` taskset regex from listing it as a taskset.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

META_SUFFIX = ".meta.json"
VERSION = 1


@dataclass
class GateConfig:
    strict: bool | None = None
    min_pass_rate: float | None = None
    min_score: float | None = None
    max_p95_ms: int | None = None
    max_cost_usd: float | None = None
    no_regression: bool = False
    baseline: str = ""
    tags: list[str] = field(default_factory=list)
    tag_mode: str = "any"
    risk_veto: bool = True
    errors: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, raw: Any) -> "GateConfig":
        config = cls()
        if raw is None:
            return config
        if not isinstance(raw, dict):
            config.errors.append("gate must be an object")
            return config
        config.strict = _boolean(raw.get("strict"), "strict", config.errors)
        config.min_pass_rate = _number(raw.get("min_pass_rate"), "min_pass_rate", config.errors)
        config.min_score = _number(raw.get("min_score"), "min_score", config.errors)
        config.max_p95_ms = _integer(raw.get("max_p95_ms"), "max_p95_ms", config.errors)
        config.max_cost_usd = _number(raw.get("max_cost_usd"), "max_cost_usd", config.errors)
        config.no_regression = bool(_boolean(raw.get("no_regression"), "no_regression", config.errors) or False)
        config.risk_veto = _boolean(raw.get("risk_veto"), "risk_veto", config.errors)
        if config.risk_veto is None:
            config.risk_veto = True
        baseline = raw.get("baseline")
        if baseline is not None:
            if isinstance(baseline, str):
                config.baseline = baseline.strip()
            else:
                config.errors.append("baseline must be a string")
        tags = raw.get("tags")
        if tags is not None:
            if isinstance(tags, list) and all(isinstance(item, str) and item.strip() for item in tags):
                config.tags = [item.strip() for item in tags]
            else:
                config.errors.append("tags must be an array of non-empty strings")
        tag_mode = raw.get("tag_mode")
        if tag_mode is not None:
            if isinstance(tag_mode, str) and tag_mode in {"any", "all"}:
                config.tag_mode = tag_mode
            else:
                config.errors.append("tag_mode must be 'any' or 'all'")
        config.errors.extend(config.validate())
        return config

    def is_empty(self) -> bool:
        return not (
            self.min_pass_rate is not None
            or self.min_score is not None
            or self.max_p95_ms is not None
            or self.max_cost_usd is not None
            or self.no_regression
            or self.baseline
            or self.tags
            or self.strict is not None
        )

    def validate(self) -> list[str]:
        errors: list[str] = []
        for name, value in (("min_pass_rate", self.min_pass_rate), ("min_score", self.min_score)):
            if value is not None and not 0.0 <= value <= 1.0:
                errors.append(f"{name} must be between 0 and 1")
        if self.max_p95_ms is not None and self.max_p95_ms < 0:
            errors.append("max_p95_ms must be >= 0")
        if self.max_cost_usd is not None and self.max_cost_usd < 0:
            errors.append("max_cost_usd must be >= 0")
        if self.tag_mode not in {"any", "all"}:
            errors.append("tag_mode must be 'any' or 'all'")
        return errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "strict": self.strict,
            "min_pass_rate": self.min_pass_rate,
            "min_score": self.min_score,
            "max_p95_ms": self.max_p95_ms,
            "max_cost_usd": self.max_cost_usd,
            "no_regression": self.no_regression,
            "baseline": self.baseline,
            "tags": list(self.tags),
            "tag_mode": self.tag_mode,
            "risk_veto": self.risk_veto,
        }


def meta_path(taskset: Path) -> Path:
    taskset = Path(taskset)
    return taskset.parent / f"{taskset.name}{META_SUFFIX}"


def load_meta(taskset: Path) -> tuple[dict[str, Any], str]:
    path = meta_path(taskset)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, ""
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {}, f"invalid gate sidecar: {exc}"
    if not isinstance(payload, dict):
        return {}, "invalid gate sidecar: expected an object"
    return payload, ""


def load_gate(taskset: Path) -> tuple[GateConfig | None, str]:
    meta, error = load_meta(taskset)
    if error:
        return None, error
    raw = meta.get("gate")
    if raw is None:
        return None, ""
    config = GateConfig.from_dict(raw)
    if config.errors:
        return None, "invalid gate config: " + "; ".join(config.errors)
    if config.is_empty():
        return None, ""
    return config, ""


def write_gate(taskset: Path, gate: GateConfig) -> Path:
    errors = gate.validate()
    if errors:
        raise ValueError("; ".join(errors))
    path = meta_path(taskset)
    meta, error = load_meta(taskset)
    if error:
        meta = {}
    meta.setdefault("version", VERSION)
    meta["gate"] = gate.to_dict()
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def clear_gate(taskset: Path) -> bool:
    path = meta_path(taskset)
    meta, error = load_meta(taskset)
    if error:
        try:
            path.unlink()
        except OSError:
            return False
        return True
    if not meta:
        return False
    meta.pop("gate", None)
    if not meta or set(meta) == {"version"}:
        try:
            path.unlink()
        except FileNotFoundError:
            return False
    else:
        path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def _number(raw: Any, label: str, errors: list[str]) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        errors.append(f"{label} must be a number")
        return None


def _integer(raw: Any, label: str, errors: list[str]) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        errors.append(f"{label} must be an integer")
        return None


def _boolean(raw: Any, label: str, errors: list[str]) -> bool | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return raw
    errors.append(f"{label} must be a boolean")
    return None
