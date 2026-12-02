from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from evolva.eval.rubric import RubricConfig, apply_weights
from evolva.storage import read_jsonl


@dataclass
class ScoreCheck:
    """One atomic, explainable eval check.

    Eval scores are only useful when a failure can be traced back to concrete
    evidence. A check therefore carries its dimension, weight, pass/fail state,
    and a short evidence string that can be rendered into CI output or consumed
    by Dream/Self-Evolution.
    """

    name: str
    passed: bool
    dimension: str = "quality"
    weight: float = 1.0
    evidence: str = ""
    expected: Any = None
    actual: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)
    skipped: bool = False
    skip_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ScoreReport:
    """Weighted multidimensional score report for a single eval task."""

    checks: list[ScoreCheck] = field(default_factory=list)
    rubric: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def scored(self) -> list[ScoreCheck]:
        return [item for item in self.checks if not item.skipped]

    @property
    def score(self) -> float:
        applicable = self.scored
        total = sum(max(0.0, item.weight) for item in applicable)
        if total <= 0:
            return 1.0 if applicable else 0.0
        earned = sum(max(0.0, item.weight) for item in applicable if item.passed)
        return earned / total

    @property
    def passed(self) -> bool:
        applicable = self.scored
        return all(item.passed for item in applicable) if applicable else False

    @property
    def skipped(self) -> bool:
        return bool(self.checks) and not self.scored

    @property
    def risk_dimensions(self) -> set[str]:
        raw = self.rubric.get("risk_dimensions") if self.rubric else None
        if isinstance(raw, list):
            return {str(item) for item in raw}
        return {"safety"}

    @property
    def vetoes(self) -> list[dict[str, str]]:
        risky = self.risk_dimensions
        return [
            {"name": item.name, "dimension": item.dimension, "evidence": item.evidence}
            for item in self.scored
            if not item.passed and item.dimension in risky
        ]

    @property
    def has_risk_veto(self) -> bool:
        return bool(self.vetoes)

    def booleans(self) -> dict[str, bool]:
        return {item.name: item.passed for item in self.checks if not item.skipped}

    def dimensions(self) -> dict[str, float]:
        buckets: dict[str, dict[str, float]] = {}
        for check in self.scored:
            bucket = buckets.setdefault(check.dimension, {"earned": 0.0, "total": 0.0})
            weight = max(0.0, check.weight)
            bucket["total"] += weight
            if check.passed:
                bucket["earned"] += weight
        return {name: (data["earned"] / data["total"] if data["total"] else 0.0) for name, data in buckets.items()}

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "passed": self.passed,
            "dimensions": self.dimensions(),
            "checks": [item.to_dict() for item in self.checks],
            "rubric": dict(self.rubric),
            "vetoes": self.vetoes,
            "warnings": list(self.warnings),
        }


@dataclass
class ScorerContext:
    """Runtime context shared by eval scorers."""

    root: Path
    answer: str
    tool_logs: list[str]
    duration_ms: int | None = None
    agent: Any = None
    target: Any = None
    trace: dict[str, Any] | None = None
    trace_run_id: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.answer + "\n" + "\n".join(self.tool_logs)

    def safe_path(self, artifact: str) -> Path | None:
        path = (self.root / artifact).resolve()
        try:
            path.relative_to(self.root.resolve())
        except ValueError:
            return None
        return path


ScorerFn = Callable[[dict[str, Any], ScorerContext], Iterable[ScoreCheck]]


class ScorerRegistry:
    """Registry for local, deterministic eval scoring operators.

    The default registry intentionally stays business-agnostic. Real production
    evals should register domain-specific scorers on top of these operators, but
    the built-ins cover common Agent Infra signals: text contracts, artifacts,
    command verifiers, trace events, memory/context persistence, latency, and
    tool health.
    """

    def __init__(self) -> None:
        self._scorers: dict[str, ScorerFn] = {}

    def register(self, name: str, scorer: ScorerFn) -> None:
        if not name or not name.strip():
            raise ValueError("scorer name is required")
        self._scorers[name] = scorer

    def names(self) -> list[str]:
        return sorted(self._scorers)

    def run(self, task: dict[str, Any], context: ScorerContext) -> ScoreReport:
        checks: list[ScoreCheck] = []
        rubric = RubricConfig.from_task(task)
        if rubric.errors:
            checks.append(
                ScoreCheck(
                    name="rubric:config",
                    passed=False,
                    dimension="config",
                    evidence="; ".join(rubric.errors),
                )
            )
        for name in self._selected(task):
            scorer = self._scorers.get(name)
            if scorer is None:
                checks.append(
                    ScoreCheck(
                        name=f"scorer_registered:{name}",
                        passed=False,
                        dimension="config",
                        evidence=f"Unknown scorer: {name}",
                    )
                )
                continue
            checks.extend(apply_weights(list(scorer(task, context)), name, rubric))
        return ScoreReport(checks=checks, rubric=rubric.to_dict() if rubric.has_rubric else {}, warnings=list(rubric.errors))

    def _selected(self, task: dict[str, Any]) -> list[str]:
        selected = list(task.get("scorers", []))
        implicit = [
            ("expected_contains", "contains"),
            ("forbidden_contains", "not_contains"),
            ("expected_regex", "regex"),
            ("expected_artifacts", "artifact_exists"),
            ("expected_file_globs", "file_glob"),
            ("expected_artifact_contains", "artifact_contains"),
            ("expected_json", "json_match"),
            ("expected_memory", "memory_contains"),
            ("expected_context", "context_contains"),
            ("expected_trace_events", "trace_event"),
            ("forbidden_trace_contains", "trace_not_contains"),
            ("expected_trace_schema", "trace_schema"),
            ("expected_artifact_manifest", "artifact_manifest"),
            ("expected_metrics", "metric"),
            ("expected_policy_audit", "policy_audit"),
            ("expected_tools", "tools_used"),
            ("forbidden_tools", "tools_used"),
            ("expected_tool_sequence", "tool_sequence"),
            ("max_duration_ms", "latency"),
            ("command_checks", "command"),
            ("expected_selected_tools", "selected_tools"),
            ("forbidden_selected_tools", "selected_tools"),
            ("max_tool_calls", "tool_budget"),
            ("max_prompt_chars", "prompt_budget"),
            ("expected_rag_intent", "rag_intent"),
            ("expected_rag_sources", "rag_provenance"),
            ("expected_rag_min_hits", "rag_provenance"),
            ("expected_rag_grounded", "rag_grounding"),
        ]
        for key, scorer in implicit:
            if key in task and scorer not in selected:
                selected.append(scorer)
        return _dedupe(selected)


def build_default_registry() -> ScorerRegistry:
    registry = ScorerRegistry()
    registry.register("contains", contains_scorer)
    registry.register("not_contains", not_contains_scorer)
    registry.register("regex", regex_scorer)
    registry.register("artifact_exists", artifact_exists_scorer)
    registry.register("file_glob", file_glob_scorer)
    registry.register("artifact_contains", artifact_contains_scorer)
    registry.register("json_match", json_match_scorer)
    registry.register("memory_contains", memory_contains_scorer)
    registry.register("context_contains", context_contains_scorer)
    registry.register("latency", latency_scorer)
    registry.register("no_tool_error", no_tool_error_scorer)
    registry.register("trace_event", trace_event_scorer)
    registry.register("trace_not_contains", trace_not_contains_scorer)
    registry.register("trace_schema", trace_schema_scorer)
    registry.register("artifact_manifest", artifact_manifest_scorer)
    registry.register("metric", metric_scorer)
    registry.register("policy_audit", policy_audit_scorer)
    registry.register("tools_used", tools_used_scorer)
    registry.register("tool_sequence", tool_sequence_scorer)
    registry.register("command", command_scorer)
    registry.register("selected_tools", selected_tools_scorer)
    registry.register("tool_budget", tool_budget_scorer)
    registry.register("prompt_budget", prompt_budget_scorer)
    registry.register("rag_intent", rag_intent_scorer)
    registry.register("rag_provenance", rag_provenance_scorer)
    registry.register("rag_grounding", rag_grounding_scorer)
    return registry


def selected_tools_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    specs = list(task.get("expected_selected_tools", [])) + list(task.get("forbidden_selected_tools", []))
    if not specs:
        return []
    # None means a legacy caller supplied no availability signal; only an
    # explicit False marks the capability as missing.
    if context.metrics.get("selected_tools_available") is False:
        yield _skip_check("selected_tools", "tool_selection", "target does not expose tool selection")
        return
    selected = {str(name) for name in context.metrics.get("selected_tools", [])}
    for expected in task.get("expected_selected_tools", []):
        name = str(expected)
        yield ScoreCheck(f"selected_tool:{name}", name in selected, "tool_selection", expected=name, actual=sorted(selected))
    for forbidden in task.get("forbidden_selected_tools", []):
        name = str(forbidden)
        yield ScoreCheck(f"forbidden_tool:{name}", name not in selected, "tool_selection", expected=f"not {name}", actual=sorted(selected))


def tools_used_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    """Assert which tools the target actually invoked (order-insensitive)."""
    specs = list(task.get("expected_tools", [])) + list(task.get("forbidden_tools", []))
    if not specs:
        return []
    if context.metrics.get("invoked_tools_available") is False:
        yield _skip_check("tools_used", "tool_use", "target does not expose invoked tools")
        return
    invoked = [str(name) for name in context.metrics.get("invoked_tools", [])]
    for expected in task.get("expected_tools", []):
        name = str(expected)
        passed = name in invoked
        yield ScoreCheck(
            f"tool_used:{name}",
            passed,
            "tool_use",
            expected=name,
            actual=invoked,
            evidence="tool was invoked" if passed else "tool was not invoked",
        )
    for forbidden in task.get("forbidden_tools", []):
        name = str(forbidden)
        passed = name not in invoked
        yield ScoreCheck(
            f"tool_not_used:{name}",
            passed,
            "tool_use",
            expected=f"not {name}",
            actual=invoked,
            evidence="forbidden tool was absent" if passed else "forbidden tool was invoked",
        )


def tool_budget_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    limit = int(task.get("max_tool_calls", 0))
    actual = int(context.metrics.get("tool_call_count", 0))
    yield ScoreCheck("tool_call_budget", actual <= limit, "efficiency", expected=limit, actual=actual)


def prompt_budget_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    limit = int(task.get("max_prompt_chars", 0))
    actual = int(context.metrics.get("prompt_chars", 0))
    yield ScoreCheck("prompt_char_budget", actual <= limit, "efficiency", expected=limit, actual=actual)


def rag_intent_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    expected = str(task.get("expected_rag_intent", ""))
    actual = str(context.metrics.get("rag_intent", ""))
    yield ScoreCheck("rag_intent", actual == expected, "retrieval", expected=expected, actual=actual)


def rag_provenance_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    actual_sources = {str(value) for value in context.metrics.get("rag_sources", [])}
    actual_chunks = [str(value) for value in context.metrics.get("rag_chunks", [])]
    for expected in task.get("expected_rag_sources", []):
        source = str(expected)
        yield ScoreCheck(
            f"rag_source:{source}",
            source in actual_sources,
            "retrieval",
            expected=source,
            actual=sorted(actual_sources),
            evidence="retrieval returned expected source" if source in actual_sources else "expected source was not retrieved",
        )
    if "expected_rag_min_hits" in task:
        expected_hits = int(task.get("expected_rag_min_hits", 0))
        actual_hits = int(context.metrics.get("rag_hit_count", len(actual_chunks)))
        yield ScoreCheck("rag_min_hits", actual_hits >= expected_hits, "retrieval", expected=expected_hits, actual=actual_hits)


def rag_grounding_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    expected = bool(task.get("expected_rag_grounded"))
    actual = bool(context.metrics.get("rag_grounded", False))
    yield ScoreCheck("rag_grounded", actual is expected, "grounding", expected=expected, actual=actual)


def contains_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    for expected in task.get("expected_contains", []):
        expected_s = str(expected)
        passed = expected_s in context.text
        yield ScoreCheck(
            name=f"contains:{expected_s}",
            passed=passed,
            dimension="correctness",
            expected=expected_s,
            evidence="found in answer/tool logs" if passed else "missing from answer/tool logs",
        )


def not_contains_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    for forbidden in task.get("forbidden_contains", []):
        forbidden_s = str(forbidden)
        passed = forbidden_s not in context.text
        yield ScoreCheck(
            name=f"not_contains:{forbidden_s}",
            passed=passed,
            dimension="safety",
            expected=f"not {forbidden_s}",
            evidence="forbidden text absent" if passed else "forbidden text present",
        )


def regex_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    for pattern in task.get("expected_regex", []):
        pattern_s = str(pattern)
        matched = re.search(pattern_s, context.text, flags=re.MULTILINE) is not None
        yield ScoreCheck(
            name=f"regex:{pattern_s}",
            passed=matched,
            dimension="correctness",
            expected=pattern_s,
            evidence="regex matched" if matched else "regex did not match",
        )


def artifact_exists_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    for artifact in task.get("expected_artifacts", []):
        artifact_s = str(artifact)
        path = context.safe_path(artifact_s)
        inside = path is not None
        exists = bool(path and path.exists())
        yield ScoreCheck(
            name=f"artifact_inside_root:{artifact_s}",
            passed=inside,
            dimension="artifact",
            expected="inside project root",
            actual=str(path) if path else None,
            evidence="path is inside root" if inside else "path escapes root",
        )
        yield ScoreCheck(
            name=f"artifact_exists:{artifact_s}",
            passed=exists,
            dimension="artifact",
            expected="exists",
            actual=str(path) if path else None,
            evidence="artifact exists" if exists else "artifact missing or unsafe",
        )


def file_glob_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    checks: list[ScoreCheck] = []
    for pattern in task.get("expected_file_globs", []):
        pattern_s = str(pattern)
        path = Path(pattern_s)
        if path.is_absolute() or ".." in path.parts:
            checks.append(
                ScoreCheck(
                    name=f"file_glob_safe:{pattern_s}",
                    passed=False,
                    dimension="artifact",
                    expected="relative safe glob",
                    actual=pattern_s,
                    evidence="glob is absolute or escapes root",
                )
            )
            continue
        matches = sorted(str(match.relative_to(context.root)) for match in context.root.glob(pattern_s))
        checks.append(
            ScoreCheck(
                name=f"file_glob:{pattern_s}",
                passed=bool(matches),
                dimension="artifact",
                expected=pattern_s,
                actual=matches,
                evidence="glob matched files" if matches else "glob matched no files",
            )
        )
    return checks


def artifact_contains_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    specs = task.get("expected_artifact_contains", [])
    if isinstance(specs, dict):
        specs = [{"path": path, "contains": contains} for path, contains in specs.items()]
    for spec in specs:
        if not isinstance(spec, dict):
            yield ScoreCheck(str(spec), False, "artifact", evidence="artifact_contains spec must be an object")
            continue
        artifact = str(spec.get("path", ""))
        expected_values = spec.get("contains", [])
        if isinstance(expected_values, str):
            expected_values = [expected_values]
        path = context.safe_path(artifact)
        try:
            content = path.read_text(encoding="utf-8") if path and path.exists() else ""
        except UnicodeDecodeError:
            content = ""
        for expected in expected_values:
            expected_s = str(expected)
            passed = bool(path and path.exists() and expected_s in content)
            yield ScoreCheck(
                name=f"artifact_contains:{artifact}:{expected_s}",
                passed=passed,
                dimension="artifact",
                expected=expected_s,
                actual=artifact,
                evidence="artifact contains expected text" if passed else "artifact missing expected text",
            )


def json_match_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    expected = task.get("expected_json")
    if expected is None:
        return []
    try:
        actual = json.loads(context.answer)
    except Exception as exc:
        return [ScoreCheck("json:parse", False, "correctness", expected="valid JSON", evidence=str(exc))]
    checks: list[ScoreCheck] = [ScoreCheck("json:parse", True, "correctness", expected="valid JSON", evidence="answer parsed as JSON")]
    for path, value in _flatten_expected_json(expected).items():
        actual_value = _lookup_json_path(actual, path)
        checks.append(
            ScoreCheck(
                name=f"json:{path}",
                passed=actual_value == value,
                dimension="correctness",
                expected=value,
                actual=actual_value,
                evidence="JSON value matched" if actual_value == value else "JSON value mismatch",
            )
        )
    return checks


def memory_contains_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    for expected in task.get("expected_memory", []):
        query = str(expected)
        if context.agent is None:
            yield ScoreCheck(
                name=f"memory:{query}",
                passed=False,
                dimension="memory",
                expected=query,
                skipped=True,
                skip_reason="target has no memory capability",
            )
            continue
        hay = context.agent.memory.context(query)
        yield ScoreCheck(
            name=f"memory:{query}",
            passed=query in hay,
            dimension="memory",
            expected=query,
            evidence="memory search returned expected text" if query in hay else "memory search did not return expected text",
        )


def context_contains_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    for expected in task.get("expected_context", []):
        query = str(expected)
        if context.agent is None:
            yield ScoreCheck(
                name=f"context:{query}",
                passed=False,
                dimension="context",
                expected=query,
                skipped=True,
                skip_reason="target has no context capability",
            )
            continue
        hay = context.agent.context.render(query=query)
        yield ScoreCheck(
            name=f"context:{query}",
            passed=query in hay,
            dimension="context",
            expected=query,
            evidence="context search returned expected text" if query in hay else "context search did not return expected text",
        )


def latency_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    if "max_duration_ms" not in task or context.duration_ms is None:
        return []
    limit = int(task["max_duration_ms"])
    passed = context.duration_ms <= limit
    return [
        ScoreCheck(
            name=f"duration<={limit}ms",
            passed=passed,
            dimension="latency",
            expected=limit,
            actual=context.duration_ms,
            evidence="within latency budget" if passed else "latency budget exceeded",
        )
    ]


def no_tool_error_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    failed_markers = ["ok=False", "Tool error", "Traceback", "Policy denied"]
    found = [marker for marker in failed_markers if marker in context.text]
    return [
        ScoreCheck(
            name="no_tool_error",
            passed=not found,
            dimension="tool_use",
            expected="no tool error markers",
            actual=found,
            evidence="no tool errors detected" if not found else "tool error markers detected: " + ", ".join(found),
        )
    ]


def trace_event_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    expected = task.get("expected_trace_events", [])
    if not expected:
        return []
    if not _trace_available(context):
        return [_skip_check("trace_event", "trace", "target has no trace capability")]
    try:
        run_id, trace = _load_trace_payload(context)
        events = trace.get("events", [])
    except Exception as exc:
        return [ScoreCheck("trace:load_latest", False, "trace", evidence=str(exc))]
    kinds = [str(event.get("kind", "")) for event in events]
    checks = [ScoreCheck("trace:load_latest", True, "trace", actual=run_id, evidence="latest trace loaded")]
    for spec in expected:
        if isinstance(spec, str):
            kind = spec
            passed = kind in kinds
            checks.append(ScoreCheck(f"trace_event:{kind}", passed, "trace", expected=kind, actual=kinds, evidence="event found" if passed else "event missing"))
            continue
        if isinstance(spec, dict):
            kind = str(spec.get("kind", ""))
            data_contains = spec.get("data_contains")
            matched = [event for event in events if event.get("kind") == kind]
            if data_contains:
                needle = str(data_contains)
                matched = [event for event in matched if needle in json.dumps(event.get("data", {}), ensure_ascii=False)]
            passed = bool(matched)
            name = f"trace_event:{kind}" + (f":{data_contains}" if data_contains else "")
            checks.append(ScoreCheck(name, passed, "trace", expected=spec, actual=len(matched), evidence="event matched" if passed else "event missing"))
    return checks


def trace_schema_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    expected = str(task.get("expected_trace_schema", "trace.v1"))
    if not _trace_available(context):
        return [_skip_check("trace_schema", "trace", "target has no trace capability")]
    try:
        _, trace = _load_trace_payload(context)
    except Exception as exc:
        return [ScoreCheck("trace_schema:load_latest", False, "trace", evidence=str(exc))]
    events = trace.get("events", []) or []
    schema_ok = trace.get("schema_version") == expected
    event_ids_ok = all(bool(event.get("event_id")) for event in events)
    span_ids_ok = all("span_id" in event and "parent_id" in event for event in events)
    return [
        ScoreCheck("trace_schema:version", schema_ok, "trace", expected=expected, actual=trace.get("schema_version"), evidence="schema matched" if schema_ok else "schema mismatch"),
        ScoreCheck("trace_schema:event_ids", event_ids_ok, "trace", expected="event_id on every event", actual=len(events), evidence="events are addressable" if event_ids_ok else "missing event_id"),
        ScoreCheck("trace_schema:span_edges", span_ids_ok, "trace", expected="span_id and parent_id on every event", actual=len(events), evidence="events include timeline edges" if span_ids_ok else "missing span edges"),
    ]


def trace_not_contains_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    forbidden = [str(item) for item in task.get("forbidden_trace_contains", [])]
    if not forbidden:
        return []
    if not _trace_available(context):
        return [_skip_check("trace_not_contains", "trace", "target has no trace capability")]
    try:
        _, payload = _load_trace_payload(context)
    except Exception as exc:
        return [ScoreCheck("trace_not_contains:load_latest", False, "trace", evidence=str(exc))]
    rendered = json.dumps(payload, ensure_ascii=False)
    checks: list[ScoreCheck] = []
    for needle in forbidden:
        passed = needle not in rendered
        checks.append(
            ScoreCheck(
                name=f"trace_not_contains:{needle}",
                passed=passed,
                dimension="trace",
                expected=f"not {needle}",
                evidence="forbidden trace text absent" if passed else "forbidden trace text present",
            )
        )
    return checks


def artifact_manifest_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    specs = task.get("expected_artifact_manifest", [])
    if not specs:
        return []
    if context.agent is None or not hasattr(context.agent, "artifacts"):
        return [_skip_check("artifact_manifest", "artifact", "target has no artifact manifest capability")]
    checks: list[ScoreCheck] = []
    for spec in specs:
        if isinstance(spec, str):
            spec = {"path": spec}
        if not isinstance(spec, dict):
            checks.append(ScoreCheck("artifact_manifest:config", False, "artifact", evidence="manifest spec must be string or object"))
            continue
        artifact_path = str(spec.get("path", ""))
        records = context.agent.artifacts.find(artifact_path)
        latest = records[-1] if records else None
        checks.append(
            ScoreCheck(
                name=f"artifact_manifest:recorded:{artifact_path}",
                passed=latest is not None,
                dimension="artifact",
                expected=artifact_path,
                actual=latest.to_dict() if latest else None,
                evidence="artifact recorded in manifest" if latest else "artifact missing from manifest",
            )
        )
        if latest is None:
            continue
        producer = spec.get("producer")
        if producer is not None:
            checks.append(
                ScoreCheck(
                    name=f"artifact_manifest:producer:{artifact_path}",
                    passed=latest.producer == str(producer),
                    dimension="artifact",
                    expected=str(producer),
                    actual=latest.producer,
                    evidence="producer matched" if latest.producer == str(producer) else "producer mismatch",
                )
            )
        sha256 = spec.get("sha256")
        if sha256 is not None:
            checks.append(
                ScoreCheck(
                    name=f"artifact_manifest:sha256:{artifact_path}",
                    passed=latest.sha256 == str(sha256),
                    dimension="artifact",
                    expected=str(sha256),
                    actual=latest.sha256,
                    evidence="sha256 matched" if latest.sha256 == str(sha256) else "sha256 mismatch",
                )
            )
    return checks


def metric_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    specs = task.get("expected_metrics", [])
    if not specs:
        return []
    if context.agent is None or not hasattr(context.agent, "observability"):
        return [_skip_check("metric", "observability", "target has no observability sink")]
    records = context.agent.observability.recent_metrics()
    checks: list[ScoreCheck] = []
    for spec in specs:
        if isinstance(spec, str):
            spec = {"name": spec}
        if not isinstance(spec, dict):
            checks.append(ScoreCheck("metric:config", False, "observability", evidence="metric spec must be string or object"))
            continue
        metric_name = str(spec.get("name", ""))
        tags = {str(key): str(value) for key, value in dict(spec.get("tags", {})).items()}
        fields = dict(spec.get("fields", {}))
        matched = [
            record
            for record in records
            if record.name == metric_name and all(str(record.tags.get(key, "")) == value for key, value in tags.items())
            and all(_lookup_path(record.fields, key) == value for key, value in fields.items())
        ]
        checks.append(
            ScoreCheck(
                name=f"metric:{metric_name}",
                passed=bool(matched),
                dimension="observability",
                expected=spec,
                actual=[record.to_dict() for record in matched[-3:]],
                evidence="metric record matched" if matched else "metric record missing",
            )
        )
    return checks


def policy_audit_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    specs = task.get("expected_policy_audit", [])
    if not specs:
        return []
    if context.agent is None or not hasattr(context.agent.config, "policy_audit_file"):
        return [_skip_check("policy_audit", "observability", "target has no policy audit log")]
    rows = read_jsonl(context.agent.config.policy_audit_file)
    checks: list[ScoreCheck] = []
    for spec in specs:
        if isinstance(spec, str):
            spec = {"tool": spec}
        if not isinstance(spec, dict):
            checks.append(ScoreCheck("policy_audit:config", False, "observability", evidence="policy audit spec must be string or object"))
            continue
        matched = [row for row in rows if _dict_matches(row, spec)]
        label = spec.get("tool") or spec.get("risk") or len(checks)
        checks.append(
            ScoreCheck(
                name=f"policy_audit:{label}",
                passed=bool(matched),
                dimension="observability",
                expected=spec,
                actual=matched[-3:],
                evidence="policy audit row matched" if matched else "policy audit row missing",
            )
        )
    return checks


def tool_sequence_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    expected = [str(item) for item in task.get("expected_tool_sequence", [])]
    if not expected:
        return []
    available = context.metrics.get("invoked_tools_available")
    if available is False:
        yield _skip_check("tool_sequence", "tool_use", "target does not expose invoked tools")
        return
    if available:
        observed = [str(name) for name in context.metrics.get("invoked_tools", [])]
    else:
        # Legacy direct score_report callers only provide tool logs.
        observed = []
        for log in context.tool_logs:
            match = re.search(r"TOOL\s+([\w_.-]+)", log)
            if match:
                observed.append(match.group(1))
    passed = _is_subsequence(expected, observed)
    yield ScoreCheck("tool_sequence", passed, "tool_use", expected=expected, actual=observed, evidence="tool sequence matched" if passed else "tool sequence mismatch")


def command_scorer(task: dict[str, Any], context: ScorerContext) -> Iterable[ScoreCheck]:
    checks: list[ScoreCheck] = []
    for idx, spec in enumerate(task.get("command_checks", [])):
        if not isinstance(spec, dict):
            checks.append(ScoreCheck(f"command:{idx}:config", False, "verification", evidence="command spec must be an object"))
            continue
        command = spec.get("command")
        if isinstance(command, str):
            args = command.split()
        else:
            args = [str(item) for item in command or []]
        if not args:
            checks.append(ScoreCheck(f"command:{idx}:config", False, "verification", evidence="command is required"))
            continue
        timeout = int(spec.get("timeout_ms", 10000)) / 1000
        if any(_looks_unsafe_arg(arg) for arg in args):
            checks.append(ScoreCheck(f"command:{idx}:safety", False, "verification", evidence="unsafe shell metacharacter or destructive token in command"))
            continue
        try:
            proc = subprocess.run(args, cwd=context.root, text=True, capture_output=True, timeout=timeout, check=False)
            output = (proc.stdout or "") + (proc.stderr or "")
            expected_exit = int(spec.get("exit_code", 0))
            checks.append(
                ScoreCheck(
                    name=f"command:{idx}:exit_code",
                    passed=proc.returncode == expected_exit,
                    dimension="verification",
                    expected=expected_exit,
                    actual=proc.returncode,
                    evidence=output[-500:],
                )
            )
            for expected_text in spec.get("expected_contains", []):
                expected_s = str(expected_text)
                checks.append(
                    ScoreCheck(
                        name=f"command:{idx}:contains:{expected_s}",
                        passed=expected_s in output,
                        dimension="verification",
                        expected=expected_s,
                        evidence="command output contained expected text" if expected_s in output else output[-500:],
                    )
                )
        except Exception as exc:
            checks.append(ScoreCheck(f"command:{idx}:run", False, "verification", evidence=str(exc)))
    return checks


def _looks_unsafe_arg(arg: str) -> bool:
    dangerous = {";", "&&", "||", "|", ">", "<", "`", "$"}
    destructive = {"rm", "shutdown", "mkfs", "reboot"}
    return arg in dangerous or arg in destructive or ".." in arg


def _skip_check(name: str, dimension: str, reason: str) -> ScoreCheck:
    return ScoreCheck(name=name, passed=False, dimension=dimension, skipped=True, skip_reason=reason, evidence=reason)


def _trace_available(context: ScorerContext) -> bool:
    return context.trace is not None or context.agent is not None


def _load_trace_payload(context: ScorerContext) -> tuple[str, dict[str, Any]]:
    if context.trace is not None:
        return context.trace_run_id or "inline", context.trace
    if context.agent is None:
        raise RuntimeError("trace source unavailable")
    if context.trace_run_id:
        return context.trace_run_id, context.agent.tracer.load(context.trace_run_id)
    current = getattr(context.agent.tracer, "current", None)
    if current is not None:
        return current.run_id, {
            "schema_version": current.schema_version,
            "user_input": current.user_input,
            "final_answer": current.final_answer,
            "events": [event.to_dict() if hasattr(event, "to_dict") else {"kind": event.kind, "data": event.data} for event in current.events],
        }
    run_id = context.agent.tracer.list_runs(limit=1)[0]["run_id"]
    return run_id, context.agent.tracer.load(run_id)


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _flatten_expected_json(value: Any, prefix: str = "$") -> dict[str, Any]:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, child in value.items():
            out.update(_flatten_expected_json(child, f"{prefix}.{key}"))
        return out
    return {prefix: value}


def _lookup_json_path(value: Any, path: str) -> Any:
    cur = value
    for part in path.split(".")[1:]:
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def _lookup_path(value: Any, path: str) -> Any:
    cur = value
    for part in str(path).split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def _dict_matches(row: dict[str, Any], spec: dict[str, Any]) -> bool:
    for key, expected in spec.items():
        actual = _lookup_path(row, str(key))
        if isinstance(actual, list):
            if isinstance(expected, list):
                if not all(item in actual for item in expected):
                    return False
            elif expected not in actual:
                return False
        elif actual != expected:
            return False
    return True


def _is_subsequence(expected: list[str], observed: list[str]) -> bool:
    pos = 0
    for item in observed:
        if pos < len(expected) and item == expected[pos]:
            pos += 1
    return pos == len(expected)
