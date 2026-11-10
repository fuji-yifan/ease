from __future__ import annotations

import time
from typing import Any

from evolva.agent.core import EvolvaAgent
from evolva.config import AgentConfig
from evolva.connectors.base import Capabilities, Capability, RunRequest, TargetAdapter, Trajectory


class EvolvaTargetAdapter(TargetAdapter):
    """Adapter for the built-in Evolva agent.

    Keeps the upstream agent as the reference implementation so native eval
    behaviour stays byte-for-byte compatible with previous releases.
    """

    kind = "evolva_native"

    def __init__(self, config: AgentConfig, *, assume_yes: bool = True, agent: EvolvaAgent | None = None):
        self.config = config
        self.agent = agent or EvolvaAgent(config, assume_yes=assume_yes)

    def capabilities(self) -> Capabilities:
        return Capabilities(
            caps=frozenset(
                {
                    Capability.RUN,
                    Capability.TRACE,
                    Capability.SESSION,
                    Capability.READ_CONFIG,
                    Capability.SETUP,
                }
            ),
            lifecycle="external",
            protocol="evolva_native",
            version="1",
        )

    def run(self, request: RunRequest) -> Trajectory:
        started = time.time()
        result = self.agent.chat(request.prompt)
        rows = self.agent.tracer.list_runs(limit=1)
        trace_run_id = str(rows[0]["run_id"]) if rows else ""
        trace: dict[str, Any] | None = None
        if trace_run_id:
            try:
                trace = self.agent.tracer.load(trace_run_id)
            except Exception:
                trace = None
        return Trajectory(
            answer=result.answer,
            tool_logs=list(result.tool_logs),
            failed_tools=list(result.failed_tools),
            stopped_by_limit=bool(result.stopped_by_limit),
            trace=trace,
            trace_run_id=trace_run_id,
            usage=dict(self.agent.last_llm_usage),
            latency_ms=int((time.time() - started) * 1000),
            model=self.config.model if self.agent.llm.available else "rule-mode",
            raw={"tool_logs": list(result.tool_logs)},
        )
