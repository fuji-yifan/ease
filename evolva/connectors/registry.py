from __future__ import annotations

from typing import Any

from evolva.config import AgentConfig
from evolva.connectors.base import TargetAdapter
from evolva.connectors.evolva_native import EvolvaTargetAdapter
from evolva.connectors.http_json import JsonHttpTarget
from evolva.connectors.http_openai import OpenAIHttpTarget

_MCP_OPTION_KEYS = {"command", "cwd", "env", "tool", "arg_name", "timeout_s", "startup_timeout_s", "log_dir"}


def build_target(kind: str, *, agent_config: AgentConfig | None = None, **options: Any) -> TargetAdapter:
    """Build a target adapter from a connector kind plus connector options."""

    normalized = kind.strip().lower()
    if normalized in {"evolva_native", "native", "builtin"}:
        return EvolvaTargetAdapter(agent_config or AgentConfig(), **options)
    if normalized in {"http_openai", "openai", "http"}:
        return OpenAIHttpTarget(**options)
    if normalized in {"http_json", "http-custom", "json_http", "rest"}:
        return JsonHttpTarget(**options)
    if normalized in {"mcp", "mcp_stdio", "mcp-stdio"}:
        from evolva.connectors.mcp_stdio import MCPStdioTarget

        return MCPStdioTarget(**{key: value for key, value in options.items() if key in _MCP_OPTION_KEYS})
    raise ValueError(f"unknown target connector: {kind}")
