from __future__ import annotations

from pathlib import Path

from evolva.connectors.base import Capabilities, Capability, RunRequest, TargetAdapter, Trajectory
from evolva.eval.harness import EvalHarness, _invoked_from_logs, _tool_call_names
from evolva.eval.scorers import ScorerContext, tool_sequence_scorer, tools_used_scorer, selected_tools_scorer


def _context(metrics: dict, tool_logs: list[str] | None = None, tmp_path: Path | None = None) -> ScorerContext:
    return ScorerContext(
        root=tmp_path or Path("."),
        answer="done",
        tool_logs=tool_logs or [],
        metrics=metrics,
    )


def test_tool_call_names_normalizes_flat_openai_and_mcp_shapes():
    calls = [
        {"name": "flat_tool"},
        {"function": {"name": "openai_tool"}, "id": "c1"},
        {"tool": "mcp_tool", "arguments": {}},
        {"function": {"arguments": "{}"}},
        "not-a-dict",
    ]
    assert _tool_call_names(calls) == ["flat_tool", "openai_tool", "mcp_tool"]


def test_invoked_from_logs_parses_native_tool_lines():
    logs = [
        "TOOL form_search ok=True\n{...}",
        "some text",
        "TOOL form_get ok=False\n{...}",
    ]
    assert _invoked_from_logs(logs) == ["form_search", "form_get"]


def test_tools_used_scorer_passes_and_fails_on_available_target(tmp_path: Path):
    context = _context({"invoked_tools": ["form_search", "form_get"], "invoked_tools_available": True}, tmp_path=tmp_path)
    checks = list(
        tools_used_scorer(
            {"expected_tools": ["form_search", "form_get"], "forbidden_tools": ["form_delete"]},
            context,
        )
    )
    assert [check.name for check in checks] == [
        "tool_used:form_search",
        "tool_used:form_get",
        "tool_not_used:form_delete",
    ]
    assert all(check.passed for check in checks)

    failing = list(
        tools_used_scorer(
            {"expected_tools": ["form_delete"], "forbidden_tools": ["form_search"]},
            context,
        )
    )
    assert not failing[0].passed
    assert not failing[1].passed


def test_tools_used_skips_when_target_lacks_tool_signal(tmp_path: Path):
    context = _context({"invoked_tools": [], "invoked_tools_available": False}, tmp_path=tmp_path)
    checks = list(tools_used_scorer({"expected_tools": ["form_search"]}, context))
    assert len(checks) == 1
    assert checks[0].skipped
    assert "does not expose invoked tools" in checks[0].skip_reason


def test_tools_used_available_but_empty_fails_instead_of_skipping(tmp_path: Path):
    # Capability declared (for example OpenAI target that made no calls):
    # zero invoked tools must fail the assertion, not hide it as skipped.
    context = _context({"invoked_tools": [], "invoked_tools_available": True}, tmp_path=tmp_path)
    checks = list(tools_used_scorer({"expected_tools": ["form_search"]}, context))
    assert len(checks) == 1
    assert not checks[0].skipped
    assert not checks[0].passed


def test_tool_sequence_matches_subsequence_from_metrics(tmp_path: Path):
    context = _context(
        {"invoked_tools": ["plan", "form_search", "form_get", "summary"], "invoked_tools_available": True},
        tmp_path=tmp_path,
    )
    check = next(iter(tool_sequence_scorer({"expected_tool_sequence": ["form_search", "form_get"]}, context)))
    assert check.passed

    bad = next(iter(tool_sequence_scorer({"expected_tool_sequence": ["form_get", "form_search"]}, context)))
    assert not bad.passed


def test_tool_sequence_skips_when_unavailable_but_falls_back_to_logs_legacy(tmp_path: Path):
    unavailable = _context({"invoked_tools": [], "invoked_tools_available": False}, tmp_path=tmp_path)
    skipped = next(iter(tool_sequence_scorer({"expected_tool_sequence": ["form_search"]}, unavailable)))
    assert skipped.skipped

    # Legacy direct score_report callers pass no availability flag; tool logs
    # are the only signal and must still be honored.
    legacy = _context({}, tool_logs=["TOOL form_search ok=True"], tmp_path=tmp_path)
    check = next(iter(tool_sequence_scorer({"expected_tool_sequence": ["form_search"]}, legacy)))
    assert check.passed


def test_selected_tools_skips_for_external_targets(tmp_path: Path):
    external = _context({"selected_tools": [], "selected_tools_available": False}, tmp_path=tmp_path)
    checks = list(selected_tools_scorer({"expected_selected_tools": ["form_search"]}, external))
    assert len(checks) == 1
    assert checks[0].skipped

    # No signal at all keeps the legacy behavior (empty set -> fail).
    legacy = _context({}, tmp_path=tmp_path)
    legacy_checks = list(selected_tools_scorer({"expected_selected_tools": ["form_search"]}, legacy))
    assert legacy_checks and not legacy_checks[0].passed


class _ToolCallingTarget(TargetAdapter):
    kind = "tool-calling"

    def __init__(self, answer: str = "ok", calls: list[dict] | None = None, available: bool | None = True, request_chars: int | None = None):
        self.answer = answer
        self.calls = calls if calls is not None else []
        self.available = available
        self.request_chars = request_chars

    def capabilities(self) -> Capabilities:
        return Capabilities(caps=frozenset({Capability.RUN}), protocol="stub", version="1")

    def run(self, request: RunRequest) -> Trajectory:
        raw: dict = {}
        if self.available is not None or self.request_chars is not None:
            meta: dict = {}
            if self.available is not None:
                meta["tool_calls_available"] = self.available
            if self.request_chars is not None:
                meta["request_chars"] = self.request_chars
            raw["_ease"] = meta
        return Trajectory(answer=self.answer, tool_calls=self.calls, raw=raw, latency_ms=1)


def test_harness_fills_invoked_tools_and_prompt_chars_from_target(temp_config):
    target = _ToolCallingTarget(
        calls=[{"name": "form_search"}, {"function": {"name": "form_get"}}],
        available=True,
        request_chars=321,
    )
    harness = EvalHarness(temp_config, target=target)
    result = harness.run_task({"id": "tools", "input": "hi", "expected_tools": ["form_search", "form_get"], "max_prompt_chars": 500})

    assert result.metrics["invoked_tools"] == ["form_search", "form_get"]
    assert result.metrics["invoked_tools_available"] is True
    assert result.metrics["prompt_chars"] == 321
    assert result.passed


def test_harness_prompt_chars_falls_back_to_last_turn_length(temp_config):
    target = _ToolCallingTarget(calls=[], available=True, request_chars=None)
    harness = EvalHarness(temp_config, target=target)
    result = harness.run_task({"id": "len", "turns": ["first", "second"], "expected_contains": ["ok"]})
    assert result.metrics["prompt_chars"] == len("second")


def test_harness_skips_tool_assertions_when_target_reports_unavailable(temp_config):
    target = _ToolCallingTarget(calls=[], available=False)
    harness = EvalHarness(temp_config, target=target)
    result = harness.run_task({"id": "skip", "input": "hi", "expected_tools": ["form_search"]})

    assert result.skipped
    assert "does not expose invoked tools" in result.skip_reason
    assert result.passed is False


def test_harness_defaults_to_log_parsing_for_native_chat(temp_config):
    # Rule-mode native agent has no LLM; the no-tool chat still must expose the
    # invocation signal honestly (available=True, empty list).
    harness = EvalHarness(temp_config, assume_yes=True)
    result = harness.run_task({"id": "native", "input": "hi", "expected_contains": ["hi"]})
    assert result.metrics["invoked_tools_available"] is True
    assert result.metrics["invoked_tools"] == []
