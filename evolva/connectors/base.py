from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal


class Capability(str, Enum):
    """What a target can actually do.

    Capabilities keep eval honest: a check that needs trace data is reported as
    skipped (not failed) when the target cannot expose traces.
    """

    RUN = "run"
    STREAM = "stream"
    TRACE = "trace"
    SESSION = "session"
    READ_CONFIG = "read_config"
    WRITE_CONFIG = "write_config"
    SETUP = "setup"


@dataclass(frozen=True)
class Capabilities:
    caps: frozenset[Capability] = field(default_factory=lambda: frozenset({Capability.RUN}))
    lifecycle: Literal["external", "managed"] = "external"
    protocol: str = "unknown"
    version: str = ""

    def has(self, cap: Capability) -> bool:
        return cap in self.caps

    def to_dict(self) -> dict[str, Any]:
        return {
            "caps": sorted(cap.value for cap in self.caps),
            "lifecycle": self.lifecycle,
            "protocol": self.protocol,
            "version": self.version,
        }


@dataclass
class RunRequest:
    task_id: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    attachments: list[str] = field(default_factory=list)
    timeout_s: int = 120
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def prompt(self) -> str:
        for message in reversed(self.messages):
            if message.get("role") == "user":
                return str(message.get("content", ""))
        return ""


@dataclass
class Trajectory:
    """Normalized result of one target invocation."""

    answer: str = ""
    tool_logs: list[str] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    failed_tools: list[Any] = field(default_factory=list)
    stopped_by_limit: bool = False
    trace: dict[str, Any] | None = None
    trace_run_id: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    latency_ms: int = 0
    model: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "answer": self.answer,
            "tool_logs": self.tool_logs,
            "tool_calls": self.tool_calls,
            "failed_tools": self.failed_tools,
            "stopped_by_limit": self.stopped_by_limit,
            "trace_run_id": self.trace_run_id,
            "usage": self.usage,
            "latency_ms": self.latency_ms,
            "model": self.model,
        }


class TargetAdapter(ABC):
    """Uniform interface for any agent under evaluation."""

    kind: str = "base"

    @abstractmethod
    def capabilities(self) -> Capabilities:
        raise NotImplementedError

    @abstractmethod
    def run(self, request: RunRequest) -> Trajectory:
        raise NotImplementedError

    def start(self) -> None:
        """Start the target if the adapter owns its lifecycle."""

    def stop(self) -> None:
        """Stop the target if the adapter owns its lifecycle."""

    def health(self) -> bool:
        return True

    def close(self) -> None:
        self.stop()
