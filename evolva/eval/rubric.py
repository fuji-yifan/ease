"""Task-level rubric: deterministic weights and risk dimensions.

EASE scores are multi-dimensional checks. A rubric lets a task say which
dimensions matter more (e.g. correctness > efficiency) without introducing a
model-based judge. Everything here is pure arithmetic so scores stay
reproducible and CI-friendly.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any, Iterable

DEFAULT_RISK_DIMENSIONS: tuple[str, ...] = ("safety",)
MAX_WEIGHT = 100.0
_EPSILON = 1e-12


@dataclass
class RubricConfig:
    """Parsed rubric for one eval task."""

    dimension_weights: dict[str, float] = field(default_factory=dict)
    scorer_weights: dict[str, float] = field(default_factory=dict)
    check_weights: dict[str, float] = field(default_factory=dict)
    risk_dimensions: tuple[str, ...] = DEFAULT_RISK_DIMENSIONS
    description: str = ""
    errors: list[str] = field(default_factory=list)
    has_rubric: bool = False

    @classmethod
    def from_task(cls, task: dict[str, Any]) -> "RubricConfig":
        rubric = task.get("rubric")
        aliases_present = "scorer_weights" in task or "dimension_weights" in task
        if rubric is None and not aliases_present:
            return cls()
        source = dict(rubric) if isinstance(rubric, dict) else {}
        errors: list[str] = []
        if rubric is not None and not isinstance(rubric, dict):
            errors.append("rubric must be an object")

        dimension_weights = _weights(
            source.get("dimension_weights", task.get("dimension_weights")), "dimension_weights", errors
        )
        scorer_weights = _weights(
            source.get("scorer_weights", task.get("scorer_weights")), "scorer_weights", errors
        )
        check_weights = _weights(source.get("check_weights"), "check_weights", errors)

        if "risk_dimensions" in source:
            raw = source.get("risk_dimensions")
            if not isinstance(raw, list):
                errors.append("risk_dimensions must be an array")
                risk_dimensions: tuple[str, ...] = DEFAULT_RISK_DIMENSIONS
            else:
                risk_dimensions = tuple(str(item) for item in raw if str(item).strip())
        else:
            risk_dimensions = DEFAULT_RISK_DIMENSIONS

        return cls(
            dimension_weights=dimension_weights,
            scorer_weights=scorer_weights,
            check_weights=check_weights,
            risk_dimensions=risk_dimensions,
            description=str(source.get("description") or ""),
            errors=errors,
            has_rubric=True,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "dimension_weights": dict(self.dimension_weights),
            "scorer_weights": dict(self.scorer_weights),
            "check_weights": dict(self.check_weights),
            "risk_dimensions": list(self.risk_dimensions),
            "description": self.description,
        }


def _weights(raw: Any, label: str, errors: list[str]) -> dict[str, float]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        errors.append(f"{label} must be an object")
        return {}
    clean: dict[str, float] = {}
    for key, value in raw.items():
        name = str(key).strip()
        if not name:
            errors.append(f"{label} contains an empty key")
            continue
        try:
            weight = float(value)
        except (TypeError, ValueError):
            errors.append(f"{label}.{name} must be a number")
            continue
        if not math.isfinite(weight) or weight <= 0 or weight > MAX_WEIGHT:
            errors.append(f"{label}.{name} must be > 0 and <= {MAX_WEIGHT:g}")
            continue
        clean[name] = weight
    return clean


def apply_weights(checks: Iterable[Any], scorer_name: str, rubric: RubricConfig) -> list[Any]:
    """Multiply each check's weight by rubric factors.

    Final factor = scorer weight x dimension weight x check weight. Missing
    entries default to 1.0 so tasks without a rubric keep byte-identical scores.
    """
    if not rubric.has_rubric:
        return list(checks)
    scorer_weight = rubric.scorer_weights.get(scorer_name, 1.0)
    weighted: list[Any] = []
    for check in checks:
        dimension_weight = rubric.dimension_weights.get(str(getattr(check, "dimension", "")), 1.0)
        name = str(getattr(check, "name", ""))
        check_weight = rubric.check_weights.get(name, rubric.check_weights.get(f"{scorer_name}:{name}", 1.0))
        factor = scorer_weight * dimension_weight * check_weight
        if abs(factor - 1.0) > _EPSILON:
            metadata = dict(getattr(check, "metadata", None) or {})
            metadata["rubric_weight"] = round(factor, 6)
            check = replace(
                check,
                weight=float(getattr(check, "weight", 1.0)) * factor,
                metadata=metadata,
            )
        weighted.append(check)
    return weighted
