from __future__ import annotations

import sys
from pathlib import Path

import pytest

from evolva.connectors.mcp_stdio import MCPStdioTarget
from evolva.connectors.registry import build_target
from evolva.connectors.http_openai import TargetRequestError
from evolva.connectors.base import Capability, RunRequest
from evolva.web.targets import (
    TargetValidationError,
    lifecycle_for,
    normalize_target_type,
    validate_target,
)

FAKE_SERVER = Path(__file__).parent / "mcp_fake_server.py"


def _target(
    *,
    behavior: str = "echo",
    tool: str = "chat",
    advertised_tool: str | None = None,
    prompt_param: str = "prompt",
    arg_name: str = "",
    timeout_s: int = 30,
) -> MCPStdioTarget:
    return MCPStdioTarget(
        command=[sys.executable, str(FAKE_SERVER)],
        env={
            "EASE_FAKE_MCP_BEHAVIOR": behavior,
            "EASE_FAKE_MCP_TOOL": advertised_tool or tool,
            "EASE_FAKE_MCP_PROMPT_PARAM": prompt_param,
        },
        tool=tool,
        arg_name=arg_name,
        timeout_s=timeout_s,
    )


def _run_request(prompt: str = "how are you?", timeout_s: int = 10) -> RunRequest:
    return RunRequest(task_id="t-1", messages=[{"role": "user", "content": prompt}], timeout_s=timeout_s)


def test_capabilities():
    caps = _target().capabilities()
    assert set(caps.caps) == {Capability.RUN}
    assert caps.lifecycle == "managed"
    assert caps.protocol == "mcp"


def test_run_echo_and_auto_arg_name():
    target = _target()
    try:
        traj = target.run(_run_request("hello mcp"))
        assert traj.answer == "echo:hello mcp"
        assert traj.tool_calls == [{"tool": "chat", "arguments": {"prompt": "hello mcp"}}]
        assert traj.latency_ms >= 0
    finally:
        target.close()


def test_auto_arg_name_follows_schema_param_name():
    # Fake server names the string parameter "question"; the connector should pick it up.
    target = _target(prompt_param="question")
    try:
        traj = target.run(_run_request("ask this"))
        assert traj.answer == "echo:ask this"
    finally:
        target.close()


def test_explicit_arg_name_is_used_verbatim():
    # Explicit arg_name wins even when the schema has a different string param.
    # Prompt lands under "prompt" which the fake ignores, so the echo is empty.
    target = _target(prompt_param="question", arg_name="prompt")
    try:
        traj = target.run(_run_request("whatever"))
        assert traj.answer == "echo:"
    finally:
        target.close()


def test_unknown_tool_raises_actionable_error():
    # Server advertises "chat"; the target asks for "bogus" -> actionable error.
    target = _target(tool="bogus", advertised_tool="chat")
    try:
        with pytest.raises(TargetRequestError) as exc:
            target.run(_run_request("hi"))
        assert exc.value.code == "MCP_TOOL_NOT_FOUND"
        assert "bogus" in str(exc.value)
    finally:
        target.close()


def test_tools_call_jsonrpc_error_surfaces():
    target = _target(behavior="error")
    try:
        with pytest.raises(TargetRequestError) as exc:
            target.run(_run_request("hi"))
        assert exc.value.code == "MCP_ERROR"
        assert "unknown tool: chat" in str(exc.value)
    finally:
        target.close()


def test_iserror_result_kept_but_logged():
    target = _target(behavior="iserror")
    try:
        traj = target.run(_run_request("boom please"))
        assert traj.answer == "echo:boom please\nboom"
        assert any("isError=true" in line for line in traj.tool_logs)
    finally:
        target.close()


def test_timeout_raises_and_process_is_reclaimed():
    target = _target(behavior="timeout")
    try:
        with pytest.raises(TargetRequestError) as exc:
            target.run(_run_request("slow", timeout_s=1))
        assert exc.value.code == "MCP_TIMEOUT"
    finally:
        target.close()
    assert target.process is None or target.process.poll() is not None


def test_run_reuses_process_across_tasks():
    target = _target()
    try:
        first = target.run(_run_request("one"))
        pid = target.process.pid
        second = target.run(_run_request("two"))
        assert target.process.pid == pid
        assert first.answer == "echo:one"
        assert second.answer == "echo:two"
    finally:
        target.close()


def test_close_is_idempotent_and_reclaims_process():
    target = _target()
    target.run(_run_request("hi"))
    target.close()
    target.close()
    assert target.process is None or target.process.poll() is not None


def test_constructor_requires_command():
    with pytest.raises(ValueError):
        MCPStdioTarget(command=[])


def test_registry_builds_mcp_target():
    target = build_target("mcp", command=[sys.executable, str(FAKE_SERVER)])
    assert isinstance(target, MCPStdioTarget)
    target.close()


def test_normalize_and_lifecycle():
    assert normalize_target_type("mcp-stdio") == "mcp"
    assert normalize_target_type("mcp_stdio") == "mcp"
    assert lifecycle_for("mcp") == "managed"
    with pytest.raises(TargetValidationError):
        normalize_target_type("carrier_pigeon")


def test_validate_target_mcp_config():
    name, kind, clean = validate_target(
        name="skill-server",
        type_="mcp",
        config={"command": ["node", "index.js"], "tool": "chat", "timeout_s": 20},
    )
    assert kind == "mcp"
    assert clean["timeout_s"] == 20

    with pytest.raises(TargetValidationError):
        validate_target(name="x", type_="mcp", config={"command": []})
    with pytest.raises(TargetValidationError):
        validate_target(name="x", type_="mcp", config={"command": "node"})
    with pytest.raises(TargetValidationError):
        validate_target(name="x", type_="mcp", config={"command": ["node"], "env": ["a"]})