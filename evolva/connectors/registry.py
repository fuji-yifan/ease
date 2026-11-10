from __future__ import annotations

from typing import Any

from evolva.config import AgentConfig
from evolva.connectors.base import TargetAdapter
from evolva.connectors.evolva_native import EvolvaTargetAdapter
from evolva.connectors.http_json import JsonHttpTarget
from evolva.connectors.http_openai import OpenAIHttpTarget


def build_target(kind: str, *, agent_config: AgentConfig | None = None, **options: Any) -> TargetAdapter:
    """Build a target adapter from a connector kind plus connector options."""

    normalized = kind.strip().lower()
    if normalized in {"evolva_native", "native", "builtin"}:
        return EvolvaTargetAdapter(agent_config or AgentConfig(), **options)
    if normalized in {"http_openai", "openai", "http"}:
        return OpenAIHttpTarget(**options)
    if normalized in {"http_json", "http-custom", "json_http", "rest"}:
        return JsonHttpTarget(**options)
    raise ValueError(f"unknown target connector: {kind}")
