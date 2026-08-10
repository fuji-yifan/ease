from __future__ import annotations

import curses
import importlib.metadata
import json
import locale
import os
import shlex
import subprocess
import sys
import textwrap
import threading
import time
from collections import deque
from dataclasses import dataclass
from enum import Enum
from queue import Empty, Queue
from typing import Any

from evolva.agent.dream import DreamEngine
from evolva.agent.evolution_analyzer import EvalEvolutionAnalyzer, TraceEvolutionAnalyzer, apply_proposals, render_analysis, render_reports
from evolva.agent.core import EvolvaAgent, TurnResult
from evolva.agent.llm import CancellationToken, LLMError
from evolva.agent.redaction import redacted_json_dumps
from evolva.config import AgentConfig, mask_secret, remove_runtime_config_keys, save_runtime_config
from evolva.loops import LoopDraftSession, LoopRunner, render_confirmed_draft, render_loop_draft, render_loop_result, render_loop_specs, render_loop_validation, validate_loop_spec
from evolva.loops.planner import is_natural_language_loop
from evolva.workflow.engine import WorkflowEngine


try:  # Textual is the preferred production TUI renderer when installed.
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Container, Horizontal, Vertical
    from textual.message import Message
    from textual.widgets import Footer, Header, RichLog, Static

    TEXTUAL_AVAILABLE = True
except Exception:  # pragma: no cover - exercised through fallback tests.
    App = object  # type: ignore[assignment]
    ComposeResult = Any  # type: ignore[misc,assignment]
    Binding = None  # type: ignore[assignment]
    Message = object  # type: ignore[assignment]
    Container = Horizontal = Vertical = Footer = Header = RichLog = Static = None  # type: ignore[assignment]
    TEXTUAL_AVAILABLE = False


@dataclass(frozen=True)
class SlashCommand:
    name: str
    description: str
    takes_argument: bool = True


SLASH_COMMANDS = (
    SlashCommand("/help", "Show keys and command index", False),
    SlashCommand("/config", "Inspect or change provider settings"),
    SlashCommand("/doctor", "Validate provider endpoint and protocol", False),
    SlashCommand("/permissions", "Inspect or change the execution mode"),
    SlashCommand("/session", "List, create, switch, rename, fork, or retry sessions"),
    SlashCommand("/resume", "Resume an interrupted agent checkpoint"),
    SlashCommand("/retry", "Retry the last failed prompt", False),
    SlashCommand("/rewind", "Preview or restore files changed by a run"),
    SlashCommand("/queue", "Inspect or clear queued prompts"),
    SlashCommand("/cancel", "Cancel the active run", False),
    SlashCommand("/tools", "List governed tools", False),
    SlashCommand("/skills", "List reusable skills", False),
    SlashCommand("/memory", "Search or inspect memory"),
    SlashCommand("/context", "Search active context"),
    SlashCommand("/todo", "Inspect or edit the task list"),
    SlashCommand("/agents", "Inspect or run role agents"),
    SlashCommand("/trace", "List traces or inspect trace context"),
    SlashCommand("/model", "Inspect or switch model"),
    SlashCommand("/policy", "Inspect execution policy", False),
    SlashCommand("/repo", "Build or search the repository index"),
    SlashCommand("/rag", "Ingest, search, inspect, or remove local knowledge"),
    SlashCommand("/mcp", "Manage MCP servers and tools"),
    SlashCommand("/image", "Ask about a local image or URL"),
    SlashCommand("/evolve", "Inspect evidence-based evolution"),
    SlashCommand("/dream", "Inspect or apply verified improvements"),
    SlashCommand("/loop", "Plan, validate, or run a loop"),
    SlashCommand("/workflow", "Run a workflow specification"),
    SlashCommand("/run", "Run one governed tool"),
    SlashCommand("/exit", "Exit Evolva", False),
)
COMMAND_NAMES = tuple(command.name for command in SLASH_COMMANDS)


def _tui_help() -> str:
    commands = "\n".join(f"  {item.name:<14} {item.description}" for item in SLASH_COMMANDS)
    return (
        "TUI keys:\n"
        "  Enter          Send message or command\n"
        "  Ctrl+J         Insert a new line\n"
        "  Left/Right     Move the cursor; Ctrl+Left/Right moves by word\n"
        "  Up/Down        Navigate input history\n"
        "  Tab            Complete slash commands\n"
        "  Shift+Tab      Cycle permission mode\n"
        "  PgUp/PgDn      Scroll conversation\n"
        "  Ctrl+C         Cancel run, or clear the current draft\n"
        "  Ctrl+D         Exit when idle\n"
        "  Ctrl+T         Toggle trace/tool panel\n"
        "  Ctrl+R         Show recent traces\n"
        "  Ctrl+X         Show latest trace context\n\n"
        "Commands:\n" + commands
    )


TUI_HELP = _tui_help()


class PermissionMode(str, Enum):
    """User-visible execution posture for policy-approved tool requests."""

    ASK = "ask"
    ACCEPT_EDITS = "accept-edits"
    PLAN = "plan"
    BYPASS = "bypass"

    def next(self) -> "PermissionMode":
        order = (self.ASK, self.ACCEPT_EDITS, self.PLAN, self.BYPASS)
        return order[(order.index(self) + 1) % len(order)]


@dataclass
class ChatLine:
    role: str
    text: str
    ts: str


@dataclass(frozen=True)
class TUIFailure:
    kind: str
    message: str
    action: str
    prompt: str = ""
    retryable: bool = False
    request_id: str = ""
    attempts: int = 1
    status_code: int | None = None

    @classmethod
    def from_exception(cls, exc: BaseException, *, prompt: str = "", context: str = "Agent") -> "TUIFailure":
        if isinstance(exc, LLMError):
            return cls(
                kind=exc.kind,
                message=str(exc),
                action=exc.action,
                prompt=prompt,
                retryable=exc.retryable,
                request_id=exc.request_id,
                attempts=exc.attempts,
                status_code=exc.status_code,
            )
        text = str(exc)
        lowered = text.lower()
        if "cancel" in lowered:
            kind, retryable, action = "cancelled", True, "Retry with /retry or resume the latest checkpoint."
        elif "timed out" in lowered or "timeout" in lowered:
            kind, retryable, action = "timeout", True, "Retry with /retry or increase the configured timeout."
        elif "network" in lowered or "urlopen" in lowered or "name or service" in lowered:
            kind, retryable, action = "network", True, "Check network access and the provider URL, then use /retry."
        else:
            kind, retryable, action = "runtime", False, "Inspect /trace context latest, then use /resume latest when available."
        return cls(kind, f"{context} error: {text}", action, prompt=prompt, retryable=retryable)

    def render(self) -> str:
        details = [f"[{self.kind.upper()}] {self.message}"]
        metadata: list[str] = []
        if self.status_code is not None:
            metadata.append(f"HTTP {self.status_code}")
        if self.request_id:
            metadata.append(f"request_id={self.request_id}")
        if self.attempts > 1:
            metadata.append(f"attempts={self.attempts}")
        if metadata:
            details.append(" · ".join(metadata))
        details.append("Next: " + self.action)
        if self.prompt:
            details.append("Actions: /retry · /resume latest · /config wizard")
        return "\n".join(details)


class TUIConfirmation:
    """Confirmation adapter used by EvolvaAgent in TUI mode."""

    def __init__(self, app: "EvolvaTUI"):
        self.app = app

    def ask(self, tool_name: str, args: dict[str, Any]) -> bool:
        if self.app.permission_mode is PermissionMode.BYPASS:
            return True
        if self.app.permission_mode is PermissionMode.PLAN:
            return False
        prompt = f"Allow tool `{tool_name}` with args {redacted_json_dumps(args, ensure_ascii=False)}? y/N"
        return self.app.request_confirmation(prompt)

    def ask_request(self, request: dict[str, Any]) -> str:
        mode = self.app.permission_mode
        if mode is PermissionMode.BYPASS:
            return "automatic"
        if mode is PermissionMode.PLAN:
            return "deny"
        capabilities = {str(item) for item in request.get("capabilities", [])}
        if mode is PermissionMode.ACCEPT_EDITS and "write_file" in capabilities and capabilities <= {"read_file", "write_file"}:
            return "automatic"
        prompt = str(request.get("summary") or f"Allow tool `{request.get('tool', '')}`?")
        return self.app.request_approval(prompt + "  [y] once / [a] session / [N] deny")


class EvolvaTUI:
    def __init__(self, assume_yes: bool = False, show_tools: bool = True, config: AgentConfig | None = None):
        self.assume_yes = assume_yes
        self.permission_mode = PermissionMode.BYPASS if assume_yes else PermissionMode.ASK
        self.agent = EvolvaAgent(config or AgentConfig(), assume_yes=assume_yes, confirmer=TUIConfirmation(self))
        self.show_tools = show_tools
        self.messages: list[ChatLine] = []
        self.tool_logs: list[str] = []
        self.input_text = ""
        self.history: list[str] = []
        self.history_index: int | None = None
        self.config_wizard: dict[str, Any] | None = None
        self.scroll = 0
        self.status = "Ready"
        self.busy = False
        self.queue: Queue[tuple[str, Any]] = Queue()
        self.confirmation_prompt: str | None = None
        self.confirmation_event: threading.Event | None = None
        self.confirmation_answer: bool | str | None = None
        self.stdscr: Any = None
        self._cached_version: str | None = None
        self.current_cancellation: CancellationToken | None = None
        self.last_failed_input = ""
        self.pending_inputs: deque[str] = deque()
        self.active_input = ""
        self.run_started_at: float | None = None
        self.current_stream_text = ""
        self.doctor_running = False
        self._git_cache: tuple[str, bool] = ("no-git", False)
        self._git_cache_at = 0.0
        self._git_refreshing = False

    def run(self) -> int:
        try:
            locale.setlocale(locale.LC_ALL, "")
        except locale.Error:
            pass
        return curses.wrapper(self._main)

    def _main(self, stdscr: Any) -> int:
        self.stdscr = stdscr
        self._safe_curs_set(1)
        self._safe_use_default_colors()
        self._init_colors()
        stdscr.keypad(True)
        stdscr.timeout(100)
        self.status = "ready"
        if not self.agent.llm.available:
            self.status = "local mode · F4 config to connect a model"

        while True:
            self._drain_queue()
            self._draw()
            ch = self._read_key(stdscr)
            if ch is None:
                continue
            if self._handle_key(ch) is False:
                return 0

    def _read_key(self, stdscr: Any) -> int | str | None:
        try:
            ch = stdscr.get_wch()
        except curses.error:
            return None
        if ch == -1:
            return None
        return ch

    def _init_colors(self) -> None:
        try:
            curses.start_color()
            curses.init_pair(1, curses.COLOR_CYAN, -1)    # user
            curses.init_pair(2, curses.COLOR_GREEN, -1)   # agent
            curses.init_pair(3, curses.COLOR_YELLOW, -1)  # system/status
            curses.init_pair(4, curses.COLOR_MAGENTA, -1) # tools
            curses.init_pair(5, curses.COLOR_RED, -1)     # errors
            curses.init_pair(6, curses.COLOR_BLUE, -1)    # panel chrome
            curses.init_pair(7, curses.COLOR_WHITE, -1)   # muted text
            curses.init_pair(8, curses.COLOR_YELLOW, -1)  # Evolva gold
        except (curses.error, ValueError):
            # Some pseudo terminals support curses drawing but not color pairs.
            # Keep TUI startup resilient and fall back to A_NORMAL rendering.
            pass

    def _safe_curs_set(self, visibility: int) -> None:
        try:
            curses.curs_set(visibility)
        except (curses.error, ValueError):
            pass

    def _safe_use_default_colors(self) -> None:
        try:
            curses.use_default_colors()
        except (curses.error, ValueError):
            pass

    def _color(self, pair: int, extra: int = 0) -> int:
        try:
            return curses.color_pair(pair) | extra
        except (curses.error, ValueError):
            return curses.A_NORMAL | extra

    def request_confirmation(self, prompt: str) -> bool:
        return self.request_approval(prompt) in {"once", "session"}

    def request_approval(self, prompt: str) -> str:
        event = threading.Event()
        self.confirmation_prompt = prompt
        self.confirmation_event = event
        self.confirmation_answer = None
        self.status = prompt
        event.wait()
        answer = str(self.confirmation_answer or "deny")
        self.confirmation_prompt = None
        self.confirmation_event = None
        self.confirmation_answer = None
        return answer

    def resolve_approval(self, scope: str) -> bool:
        """Resolve the currently visible approval from either TUI renderer."""

        if self.confirmation_event is None:
            return False
        normalized = scope if scope in {"once", "session"} else "deny"
        self.confirmation_answer = normalized
        if normalized == "once":
            self.status = "Tool approved once."
        elif normalized == "session":
            self.status = "Tool approved for this session."
        else:
            self.status = "Tool denied."
        self.confirmation_event.set()
        return True

    def set_permission_mode(self, mode: PermissionMode | str) -> PermissionMode:
        resolved = mode if isinstance(mode, PermissionMode) else PermissionMode(str(mode))
        if resolved is not self.permission_mode:
            self.agent.session_approvals.clear()
        self.permission_mode = resolved
        self.agent.assume_yes = resolved is PermissionMode.BYPASS
        self.status = f"Permission mode: {resolved.value}"
        return resolved

    def _handle_key(self, ch: int | str) -> bool | None:
        text = self._key_text(ch)
        if self.confirmation_event is not None:
            if text in ("y", "Y"):
                self.resolve_approval("once")
            elif text in ("a", "A"):
                self.resolve_approval("session")
            elif text in ("n", "N", "\x1b", "\n", "\r") or self._is_key(ch, curses.KEY_ENTER):
                self.resolve_approval("deny")
            return None
        if self.busy:
            if text == "\x0b":  # Ctrl+K
                self.cancel_active()
            elif self._is_key(ch, curses.KEY_PPAGE):
                self.scroll += 3
            elif self._is_key(ch, curses.KEY_NPAGE):
                self.scroll = max(0, self.scroll - 3)
            return None

        if text in ("\n", "\r") or self._is_key(ch, curses.KEY_ENTER):
            line = self.input_text.strip()
            self.input_text = ""
            self.history_index = None
            if not line:
                return None
            if self.config_wizard is not None:
                self._handle_config_wizard_input(line)
                return None
            self.history.append(self._sanitize_display_line(line))
            if line in {"/exit", "/quit"}:
                return False
            self._submit(line)
            return None
        if text == "\x0c":  # Ctrl+L
            self.messages.clear()
            self.tool_logs.clear()
            self.scroll = 0
            self.status = "Cleared."
            return None
        if text == "\x14":  # Ctrl+T
            self.show_tools = not self.show_tools
            self.status = "Tool panel " + ("on" if self.show_tools else "off")
            return None
        if text == "\x12":  # Ctrl+R
            self._show_recent_traces()
            return None
        if text == "\x18":  # Ctrl+X
            self._show_latest_trace_context()
            return None
        if self._is_key(ch, curses.KEY_F2):
            self.input_text = "/model "
            self.status = "Type a model name, then Enter. Use /model to view current model."
            return None
        if self._is_key(ch, curses.KEY_F4):
            self.input_text = "/config wizard"
            self.status = "Press Enter to configure model, base URL, and API key."
            return None
        if text == "\x1b":  # Esc
            self.input_text = ""
            if self.config_wizard is not None:
                self.config_wizard = None
                self.status = "Config wizard cancelled."
                return None
            self.status = "Input cleared."
            return None
        if text in ("\b", "\x7f") or self._is_key(ch, curses.KEY_BACKSPACE):
            self.input_text = self.input_text[:-1]
            return None
        if self._is_key(ch, curses.KEY_PPAGE):
            self.scroll += 5
            return None
        if self._is_key(ch, curses.KEY_NPAGE):
            self.scroll = max(0, self.scroll - 5)
            return None
        if self._is_key(ch, curses.KEY_UP):
            if self.history:
                if self.history_index is None:
                    self.history_index = len(self.history) - 1
                else:
                    self.history_index = max(0, self.history_index - 1)
                self.input_text = self.history[self.history_index]
            return None
        if self._is_key(ch, curses.KEY_DOWN):
            if self.history_index is not None:
                self.history_index += 1
                if self.history_index >= len(self.history):
                    self.history_index = None
                    self.input_text = ""
                else:
                    self.input_text = self.history[self.history_index]
            return None
        if text == "\t":  # Tab quick complete common slash commands
            self._complete_command()
            return None
        if text and text.isprintable():
            self.input_text += text
        return None

    def _key_text(self, ch: int | str) -> str:
        if isinstance(ch, str):
            return ch
        try:
            return chr(ch)
        except (TypeError, ValueError):
            return ""

    def _is_key(self, ch: int | str, *keys: int) -> bool:
        return isinstance(ch, int) and ch in keys

    def _complete_command(self) -> None:
        matches = [name for name in COMMAND_NAMES if name.startswith(self.input_text)]
        if len(matches) == 1:
            item = next(command for command in SLASH_COMMANDS if command.name == matches[0])
            self.input_text = matches[0] + (" " if item.takes_argument else "")
            self.status = f"Completed {matches[0]}"
        elif matches:
            self.status = "Matches: " + ", ".join(matches)

    def _submit(self, line: str) -> None:
        self.scroll = 0
        self._add_user(self._sanitize_display_line(line))
        if line.startswith("/"):
            self._handle_command(line)
            return
        self.busy = True
        self.status = "Agent thinking..."
        self._launch_chat(line)

    def _launch_chat(self, line: str) -> None:
        token = CancellationToken()
        self.current_cancellation = token
        self.active_input = line
        self.run_started_at = time.monotonic()
        threading.Thread(target=self._worker_chat, args=(line, token), daemon=True).start()

    def enqueue_input(self, line: str) -> int:
        line = line.strip()
        if not line:
            return len(self.pending_inputs)
        self.pending_inputs.append(line)
        self.status = f"Queued {len(self.pending_inputs)} prompt(s)"
        self.agent.tracer.event("prompt_queued", {"queue_depth": len(self.pending_inputs), "chars": len(line)})
        return len(self.pending_inputs)

    def _start_next_queued(self) -> bool:
        if self.busy or not self.pending_inputs:
            return False
        line = self.pending_inputs.popleft()
        self._add_system(f"Starting queued input ({len(self.pending_inputs)} remaining).")
        if line.startswith("/"):
            self._handle_command(line)
            if not self.busy:
                self._start_next_queued()
            return True
        self.busy = True
        self.status = "thinking"
        self._launch_chat(line)
        return True

    def _finish_active(self) -> None:
        self.busy = False
        self.current_cancellation = None
        self.active_input = ""
        self.run_started_at = None
        self.status = "Ready"
        self._start_next_queued()

    def cancel_active(self) -> bool:
        if not self.busy or self.current_cancellation is None:
            self._add_system("No cancellable run is active.")
            return False
        self.current_cancellation.cancel()
        self.status = "Cancelling current run..."
        return True

    def _worker_chat(self, line: str, cancellation_token: CancellationToken | None = None) -> None:
        try:
            result = self.agent.chat(
                line,
                cancellation_token=cancellation_token,
                event_callback=self._queue_agent_event,
                stream_response=True,
            )
            self.queue.put(("agent_result", result))
        except Exception as exc:
            self.queue.put(("error", TUIFailure.from_exception(exc, prompt=line)))

    def _worker_chat_image(self, question: str, image: str) -> None:
        try:
            result = self.agent.chat(question, image_sources=[image], event_callback=self._queue_agent_event)
            self.queue.put(("agent_result", result))
        except Exception as exc:
            self.queue.put(("error", f"Image chat error: {exc}"))

    def _worker_provider_doctor(self) -> None:
        try:
            timeout = min(15, max(1, int(self.agent.config.request_timeout)))
            self.queue.put(("doctor_result", self.agent.llm.probe(timeout=timeout)))
        except Exception as exc:
            self.queue.put(("doctor_error", TUIFailure.from_exception(exc, context="Provider doctor")))

    def _worker_resume(self, run_id: str) -> None:
        try:
            result = self.agent.resume(run_id, event_callback=self._queue_agent_event)
            self.queue.put(("agent_result", result))
        except Exception as exc:
            self.queue.put(("error", f"Resume error: {exc}"))

    def _queue_agent_event(self, event: dict[str, Any]) -> None:
        kind = str(event.get("kind", ""))
        raw_data = event.get("data")
        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        if kind == "llm_stream_start":
            self.queue.put(("agent_stream_reset", data))
            return
        if kind == "llm_delta":
            self.queue.put(("agent_delta", str(data.get("delta") or "")))
            return
        rendered = self._format_agent_event(event)
        if rendered:
            self.queue.put(("agent_event", rendered))

    @staticmethod
    def _format_agent_event(event: dict[str, Any]) -> str:
        kind = str(event.get("kind", ""))
        raw_data = event.get("data")
        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        if kind == "langgraph_node" and data.get("node") == "analyze":
            return "PLAN  " + " -> ".join(str(item) for item in data.get("plan", []))
        if kind == "langgraph_node" and data.get("node") == "tool":
            return f"ACT   {data.get('tool', 'tool')}"
        if kind == "tool_call_start":
            return f"RUN   {data.get('tool', 'tool')}"
        if kind == "model_route":
            return f"MODEL {data.get('tier', 'default')} -> {data.get('selected', '')}"
        if kind == "model_fallback":
            return f"MODEL fallback {data.get('failed_model', '')} -> {data.get('next_model', '')}"
        if kind == "verification":
            state = "passed" if data.get("passed") else "needs recovery"
            reasons = "; ".join(str(item) for item in data.get("reasons", []))
            return f"VERIFY {state}" + (f" · {reasons}" if reasons else "")
        if kind == "recovery":
            return f"RECOVER attempt {data.get('attempt', 0)} · " + "; ".join(str(item) for item in data.get("reasons", []))
        if kind == "checkpoint_resumed":
            return f"RESUME {data.get('run_id', '')} from step {data.get('step', 0)}"
        return ""

    def _handle_command(self, line: str) -> None:
        try:
            if line == "/help":
                self._add_system(TUI_HELP)
            elif line == "/doctor":
                diagnostics = self.agent.llm.diagnostics()
                self._add_system(
                    "Provider doctor\n"
                    f"- configured: {'yes' if diagnostics['available'] else 'no'}\n"
                    f"- mode: {diagnostics['mode']}\n"
                    f"- endpoint: {diagnostics['endpoint']}\n"
                    f"- model: {diagnostics['model']}\n"
                    f"- timeout/retries: {diagnostics['timeout']}s/{diagnostics['retries']}\n"
                    f"- network check: {'already running' if self.doctor_running else 'starting'}"
                )
                if not diagnostics["available"]:
                    self._add_error("Provider preflight skipped: no credential is configured. Next: /config wizard")
                elif not self.doctor_running:
                    self.doctor_running = True
                    if not self.busy:
                        self.status = "Checking provider..."
                    threading.Thread(target=self._worker_provider_doctor, daemon=True).start()
            elif line == "/retry":
                if not self.last_failed_input:
                    self._add_system("No failed prompt is available to retry.")
                else:
                    self.busy = True
                    self.status = "Retrying failed prompt..."
                    self._launch_chat(self.last_failed_input)
            elif line.startswith("/queue"):
                action = line.removeprefix("/queue").strip()
                if action == "clear":
                    count = len(self.pending_inputs)
                    self.pending_inputs.clear()
                    self._add_system(f"Cleared {count} queued input(s).")
                elif action:
                    self._add_system("Usage: /queue | /queue clear")
                elif not self.pending_inputs:
                    self._add_system("Input queue is empty.")
                else:
                    rows = [f"Queued inputs ({len(self.pending_inputs)}):"]
                    rows.extend(f"- {index}. {self._sanitize_display_line(item)[:160]}" for index, item in enumerate(self.pending_inputs, 1))
                    self._add_system("\n".join(rows))
            elif line.startswith("/permissions"):
                requested = line.removeprefix("/permissions").strip()
                if not requested:
                    self._add_system(
                        f"Permission mode: {self.permission_mode.value}\n"
                        "Modes: ask, accept-edits, plan, bypass. Shift+Tab cycles modes."
                    )
                else:
                    try:
                        mode = self.set_permission_mode(requested)
                    except ValueError:
                        self._add_error("Unknown permission mode. Use ask, accept-edits, plan, or bypass.")
                    else:
                        self._add_system(f"Permission mode changed to `{mode.value}`.")
            elif line.startswith("/config"):
                self._handle_config_command(line.removeprefix("/config").strip())
            elif line == "/cancel":
                self.cancel_active()
            elif line.startswith("/session"):
                self._handle_session_command(line.removeprefix("/session").strip())
            elif line.startswith("/resume"):
                requested = line.removeprefix("/resume").strip()
                checkpoints = self.agent.checkpoints.list(limit=20)
                if not requested:
                    if not checkpoints:
                        self._add_system("No interrupted agent runs.")
                    else:
                        rows = ["Interrupted agent runs:"]
                        rows.extend(
                            f"- {item['run_id']} [{item['status']}] step={item['step']} {item['user_message']}"
                            for item in checkpoints
                        )
                        self._add_system("\n".join(rows))
                elif requested == "latest" and not checkpoints:
                    self._add_system("No interrupted agent runs.")
                else:
                    run_id = str(checkpoints[0]["run_id"]) if requested == "latest" and checkpoints else requested
                    self.busy = True
                    self.status = f"Resuming {run_id}..."
                    threading.Thread(target=self._worker_resume, args=(run_id,), daemon=True).start()
            elif line.startswith("/rewind"):
                requested = line.removeprefix("/rewind").strip()
                if not requested:
                    rewind_rows = self.agent.file_checkpoints.list(limit=20)
                    if not rewind_rows:
                        self._add_system("No file rewind checkpoints.")
                    else:
                        lines = ["File rewind checkpoints:"]
                        lines.extend(f"- {row['run_id']} files={row['files']} {', '.join(row['paths'])}" for row in rewind_rows)
                        lines.append("Preview with `/rewind show <run_id>`; restore with `/rewind apply <run_id>`.")
                        self._add_system("\n".join(lines))
                elif requested.startswith("show"):
                    run_id = requested.removeprefix("show").strip() or "latest"
                    preview = self.agent.file_checkpoints.preview(run_id)
                    lines = [f"File rewind preview `{preview['run_id']}`:"]
                    lines.extend(
                        f"- {item['path']} ({'restore' if item['before_exists'] else 'remove created file'})"
                        for item in preview["files"]
                    )
                    self._add_system("\n".join(lines))
                elif requested.startswith("apply"):
                    args = requested.removeprefix("apply").strip().split()
                    force = "--force" in args
                    run_id = next((item for item in args if item != "--force"), "latest")
                    resolved = self.agent.file_checkpoints.resolve_run_id(run_id)
                    self.busy = True
                    self.status = f"Waiting to rewind {resolved}..."
                    threading.Thread(target=self._worker_rewind, args=(resolved, force), daemon=True).start()
                else:
                    self._add_system("Usage: /rewind | /rewind show [run_id|latest] | /rewind apply [run_id|latest] [--force]")
            elif line == "/tools":
                self._add_system(self.agent.tools.describe())
            elif line == "/skills":
                skills = self.agent.skills.list()
                body = "\n".join(f"- {s.name}: {s.path}" for s in skills) or "No skills"
                self._add_system(body)
            elif line.startswith("/memory"):
                query = line.removeprefix("/memory").strip()
                if query in {"stats", "stat", "status"}:
                    self._add_system(self.agent.memory.render_stats())
                elif query.startswith("recent"):
                    parts = query.split()
                    limit = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 10
                    self._add_system(self.agent.memory.render_items(limit=limit))
                elif query.startswith("search "):
                    self._add_system(self.agent.memory.render_items(query=query.removeprefix("search ").strip(), limit=10))
                else:
                    self._add_system(self.agent.memory.context(query))
            elif line.startswith("/context"):
                query = line.removeprefix("/context").strip()
                self._add_system(self.agent.context.render(query=query))
            elif line.startswith("/todo"):
                rest = line.removeprefix("/todo").strip()
                if not rest:
                    self._add_system(self.agent.todos.render(include_done=True))
                elif rest.startswith("add "):
                    item = self.agent.todos.add(rest.removeprefix("add ").strip())
                    self._add_system(f"Added todo #{item.id}: {item.title}")
                elif rest.startswith("done "):
                    item = self.agent.todos.update(int(rest.removeprefix("done ").strip()), status="done")
                    self._add_system(f"Done todo #{item.id}: {item.title}")
                else:
                    self._add_system("Usage: /todo | /todo add <title> | /todo done <id>")
            elif line == "/agents":
                self._add_system(self.agent.coordinator.list_roles())
            elif line.startswith("/trace"):
                rest = line.removeprefix("/trace").strip()
                if rest in {"", "list"}:
                    self._show_recent_traces()
                elif rest.startswith("show "):
                    self._add_system(self.agent.tracer.render(rest.removeprefix("show ").strip()))
                elif rest.startswith("context "):
                    run_id = rest.removeprefix("context ").strip()
                    if run_id in {"", "latest"}:
                        self._show_latest_trace_context()
                    else:
                        self._add_system(self.agent.tracer.render_context(run_id))
                else:
                    self._add_system("Usage: /trace list | /trace show <run_id> | /trace context <run_id|latest>")
            elif line.startswith("/model"):
                self._handle_model_command(line.removeprefix("/model").strip())
            elif line == "/policy":
                self._add_system(self.agent.policy.as_tool_result().output)
            elif line.startswith("/repo"):
                rest = line.removeprefix("/repo").strip()
                if rest in {"", "build"}:
                    result = self.agent._call_tool("repo_index_build", {})
                elif rest == "status":
                    result = self.agent._call_tool("repo_index_status", {})
                elif rest.startswith("search "):
                    result = self.agent._call_tool("repo_index_search", {"query": rest.removeprefix("search ").strip()})
                else:
                    self._add_system("Usage: /repo build | /repo status | /repo search <query>")
                    return
                self._add_system(result.output)
            elif line.startswith("/rag"):
                rest = line.removeprefix("/rag").strip()
                namespace = self.agent.config.rag_namespace
                if rest in {"", "status"}:
                    result = self.agent._call_tool("rag_status", {"namespace": namespace})
                elif rest.startswith("search "):
                    result = self.agent._call_tool(
                        "rag_search",
                        {"query": rest.removeprefix("search ").strip(), "namespace": namespace, "limit": self.agent.config.rag_top_k},
                    )
                elif rest.startswith("ingest "):
                    result = self.agent._call_tool(
                        "rag_ingest",
                        {"path": rest.removeprefix("ingest ").strip(), "namespace": namespace, "recursive": True, "prune": False},
                    )
                elif rest.startswith("delete "):
                    result = self.agent._call_tool(
                        "rag_delete",
                        {"source": rest.removeprefix("delete ").strip(), "namespace": namespace},
                    )
                else:
                    self._add_system("Usage: /rag status | /rag ingest <path> | /rag search <query> | /rag delete <source>")
                    return
                self._add_system(result.output)
            elif line.startswith("/mcp"):
                rest = line.removeprefix("/mcp").strip()
                if not rest:
                    self._add_system(self.agent._call_tool("mcp_servers", {}).output)
                elif rest.startswith("add "):
                    parts = shlex.split(rest.removeprefix("add ").strip())
                    if len(parts) < 2:
                        self._add_system("Usage: /mcp add <name> <command> [args...]")
                    else:
                        self._add_system(self.agent._call_tool("mcp_add_server", {"name": parts[0], "command": parts[1], "args": parts[2:]}).output)
                elif rest.startswith("remove "):
                    name = rest.removeprefix("remove ").strip()
                    self._add_system(self.agent._call_tool("mcp_remove_server", {"name": name}).output)
                elif rest.startswith("tools"):
                    server = rest.removeprefix("tools").strip()
                    self._add_system(self.agent._call_tool("mcp_tools", {"server": server}).output)
                elif rest.startswith("health"):
                    server = rest.removeprefix("health").strip()
                    self._add_system(self.agent._call_tool("mcp_health", {"server": server}).output)
                else:
                    self._add_system("Usage: /mcp | /mcp add <name> <command> [args...] | /mcp remove <name> | /mcp tools [server] | /mcp health [server] | /run mcp_call {...}")
            elif line.startswith("/image"):
                rest = line.removeprefix("/image").strip()
                if not rest:
                    self._add_system("Usage: /image <path-or-url> [question]")
                else:
                    parts = shlex.split(rest)
                    image = parts[0]
                    question = " ".join(parts[1:]) or "请分析这张图片。"
                    self.busy = True
                    self.status = "Agent reading image..."
                    thread = threading.Thread(target=self._worker_chat_image, args=(question, image), daemon=True)
                    thread.start()
            elif line.startswith("/evolve"):
                feedback = line.removeprefix("/evolve").strip()
                if feedback in {"status", "stats"}:
                    self._add_system(self.agent.evolution.render_status())
                elif feedback in {"audit", "health"}:
                    trace_analysis = TraceEvolutionAnalyzer(self.agent.tracer).analyze()
                    eval_analysis = EvalEvolutionAnalyzer(self.agent.config.eval_results_dir).analyze_file()
                    self._add_system(self.agent.evolution.render_audit(trace_analysis=trace_analysis, eval_analysis=eval_analysis))
                elif feedback in {"trace", "analyze", "analyze-traces"}:
                    self._add_system(render_analysis(TraceEvolutionAnalyzer(self.agent.tracer).analyze()))
                elif feedback in {"apply-trace", "apply-traces"}:
                    analysis = TraceEvolutionAnalyzer(self.agent.tracer).analyze()
                    reports = apply_proposals(self.agent.evolution, analysis.proposals)
                    self._add_system(render_analysis(analysis) + "\n" + render_reports(reports))
                elif feedback.startswith("eval") or feedback.startswith("from-eval") or feedback.startswith("apply-eval"):
                    parts = shlex.split(feedback)
                    apply = bool(parts and parts[0] in {"from-eval", "apply-eval"})
                    path = self.agent.sandbox.resolve(parts[1]) if len(parts) > 1 else None
                    analysis = EvalEvolutionAnalyzer(self.agent.config.eval_results_dir).analyze_file(path)
                    body = render_analysis(analysis)
                    if apply:
                        body += "\n" + render_reports(apply_proposals(self.agent.evolution, analysis.proposals))
                    self._add_system(body)
                else:
                    report = self.agent.evolution.evolve(feedback, task="manual TUI feedback")
                    actions = "\n".join(f"- {action}" for action in report.actions)
                    self._add_system(
                        f"已进化：{report.summary()}\n"
                        f"置信度：{report.confidence:.2f}，记忆写入：{report.memory_written}\n"
                        f"动作：\n{actions}\n"
                        f"技能：{report.skill_name} ({report.skill_path})"
                    )
            elif line.startswith("/dream"):
                rest = line.removeprefix("/dream").strip()
                parts = shlex.split(rest) if rest else []
                engine = DreamEngine(self.agent)
                if parts and parts[0] in {"status", "health"}:
                    self._add_system(engine.render_status())
                    return
                if parts and parts[0] in {"backlog", "candidates"}:
                    self._add_system(engine.render_backlog())
                    return
                if parts and parts[0] == "verify":
                    limit = 20
                    tasks_path = None
                    promote = "--promote" in parts
                    for idx, part in enumerate(parts):
                        if part in {"--limit", "-n"} and idx + 1 < len(parts):
                            limit = int(parts[idx + 1])
                        elif part in {"--tasks", "--eval"} and idx + 1 < len(parts):
                            tasks_path = self.agent.sandbox.resolve(parts[idx + 1])
                    self._add_system(engine.render_verification(engine.verify_backlog(tasks_path=tasks_path, limit=limit, promote=promote)))
                    return
                apply = bool(parts and parts[0] in {"apply", "--apply"})
                limit = 20
                report_path = None
                min_confidence = None
                for idx, part in enumerate(parts):
                    if part in {"--limit", "-n"} and idx + 1 < len(parts):
                        limit = int(parts[idx + 1])
                    elif part in {"--report", "-r"} and idx + 1 < len(parts):
                        report_path = self.agent.sandbox.resolve(parts[idx + 1])
                    elif part in {"--min-confidence", "--threshold"} and idx + 1 < len(parts):
                        min_confidence = float(parts[idx + 1])
                dream_report = engine.run(trace_limit=limit, eval_report=report_path, apply=apply, min_confidence=min_confidence)
                self._add_system(engine.render(dream_report))
            elif line.startswith("/loop"):
                rest = line.removeprefix("/loop").strip()
                runner = LoopRunner(self.agent)
                session = LoopDraftSession.for_agent(self.agent)
                if rest in {"", "list"}:
                    self._add_system(render_loop_specs(runner.list_specs()))
                elif rest == "help":
                    self._add_system("Usage: /loop <request> | /loop plan <request> | /loop revise <feedback> | /loop approve <confirmation> | /loop show-draft | /loop confirm | /loop execute | /loop save <name> | /loop cancel | /loop list/show/validate/dry-run/run")
                elif is_natural_language_loop(rest) or rest.startswith("plan "):
                    request = rest.removeprefix("plan ").strip() if rest.startswith("plan ") else rest
                    self._add_system(render_loop_draft(session.plan(request, agent=self.agent)))
                elif rest == "show-draft":
                    self._add_system(render_loop_draft(session.require_draft(), show_spec=True))
                elif rest.startswith("revise "):
                    self._add_system(render_loop_draft(session.revise(rest.removeprefix("revise ").strip())))
                elif rest.startswith("approve") or rest.startswith("accept"):
                    parts = rest.split(maxsplit=1)
                    confirmation = parts[1].strip() if len(parts) > 1 else "用户确认按当前默认方案继续执行。"
                    self._add_system(render_loop_draft(session.accept_review(confirmation)))
                elif rest == "confirm":
                    self._add_system(render_confirmed_draft(session.confirm(agent=self.agent)))
                elif rest == "execute":
                    draft = session.require_draft()
                    if draft.status != "ready_to_run":
                        self._add_system("Active Loop draft is not ready. Run `/loop confirm` first and resolve validation/open-question issues.")
                    else:
                        session.mark_running()
                        self.busy = True
                        self.status = "Running generated loop..."
                        thread = threading.Thread(target=self._worker_loop_spec, args=(draft.loop_spec, session), daemon=True)
                        thread.start()
                elif rest.startswith("save"):
                    path = session.save_loop(rest.removeprefix("save").strip())
                    self._add_system(f"Saved Loop spec: {path}")
                elif rest == "cancel":
                    session.clear()
                    self._add_system("Cancelled active Loop draft.")
                elif rest.startswith("show "):
                    spec = runner.load(rest.removeprefix("show ").strip())
                    self._add_system(json.dumps(spec.to_dict(), ensure_ascii=False, indent=2))
                elif rest.startswith("validate "):
                    spec = runner.load(rest.removeprefix("validate ").strip())
                    self._add_system(render_loop_validation(spec, agent=self.agent, strict_policy=True))
                elif rest.startswith("dry-run "):
                    spec = runner.load(rest.removeprefix("dry-run ").strip())
                    validation = validate_loop_spec(spec, agent=self.agent, strict_policy=True)
                    lines = [f"Loop dry-run: {spec.id}", f"- Status: {'ok' if validation.ok else 'failed'}"]
                    lines.extend(f"- Warning: {warning}" for warning in validation.warnings)
                    lines.extend(f"- Error: {error}" for error in validation.errors)
                    if validation.ok:
                        lines.append("- Execution: not run")
                    self._add_system("\n".join(lines))
                elif rest.startswith("run "):
                    self.busy = True
                    self.status = "Running loop..."
                    thread = threading.Thread(target=self._worker_loop, args=(rest.removeprefix("run ").strip(),), daemon=True)
                    thread.start()
                else:
                    self._add_system("Usage: /loop <request> | /loop plan <request> | /loop revise <feedback> | /loop approve <confirmation> | /loop show-draft | /loop confirm | /loop execute | /loop save <name> | /loop cancel | /loop list/show/validate/dry-run/run")
            elif line.startswith("/workflow"):
                rest = line.removeprefix("/workflow").strip()
                if not rest:
                    self._add_system("Usage: /workflow <json-spec-path>")
                    return
                self.busy = True
                self.status = "Running workflow..."
                thread = threading.Thread(target=self._worker_workflow, args=(rest,), daemon=True)
                thread.start()
            elif line.startswith("/run"):
                self.busy = True
                self.status = "Running tool..."
                thread = threading.Thread(target=self._worker_run_tool, args=(line,), daemon=True)
                thread.start()
            else:
                self._add_system("Unknown command. Use /help.")
        except Exception as exc:
            self._add_error(str(exc))

    def _handle_model_command(self, value: str) -> None:
        if not value:
            choices = ", ".join(self._model_choices()) or "set EVOLVA_MODEL_CHOICES=model-a,model-b"
            self._add_system(
                f"Current model: {self.agent.config.model}\n"
                f"Provider: {self.agent.config.base_url}\n"
                f"API key: {mask_secret(self.agent.config.api_key)}\n"
                f"Temperature: {self.agent.config.temperature}\n"
                f"Available shortcuts: {choices}\n"
                f"Switch with /model <name>, configure with /config wizard, or press F2/F4."
            )
            return
        if value in {"next", "cycle"}:
            value = self._next_model()
        switched = self.agent.set_model(value)
        self.status = f"Model switched to {switched}"
        self._add_system(f"Switched model: {switched}")

    def _handle_session_command(self, value: str) -> None:
        if value in {"", "list"}:
            current = self.agent.active_session.id
            rows = self.agent.sessions.list()
            body = "\n".join(
                f"{'*' if session.id == current else '-'} {session.id}  {session.name}  messages={len(session.messages)}"
                for session in rows
            )
            self._add_system(body or "No sessions.")
            return
        if value.startswith("new"):
            session = self.agent.new_session(value.removeprefix("new").strip() or "New session")
            self._add_system(f"Created session {session.id}: {session.name}")
            return
        if value.startswith("use "):
            session = self.agent.switch_session(value.removeprefix("use ").strip())
            self._add_system(f"Switched to session {session.id}: {session.name}")
            return
        if value.startswith("rename "):
            session = self.agent.rename_session(value.removeprefix("rename ").strip())
            self._add_system(f"Renamed session {session.id}: {session.name}")
            return
        if value.startswith("fork"):
            session = self.agent.fork_session(value.removeprefix("fork").strip())
            self._add_system(f"Forked session {session.id}: {session.name}")
            return
        if value == "retry":
            prompt = self.agent.retry_session_prompt()
            if not prompt:
                self._add_system("Current session has no user turn to retry.")
                return
            self.busy = True
            self.status = "Retrying last session turn..."
            self._launch_chat(prompt)
            return
        self._add_system("Usage: /session list | /session new [name] | /session use <id> | /session rename <name> | /session fork [name] | /session retry")

    def _handle_config_command(self, value: str) -> None:
        if not value:
            self._add_system(
                "Provider configuration\n"
                f"- model: {self.agent.config.model}\n"
                f"- base_url: {self.agent.config.base_url}\n"
                f"- api_mode: {self.agent.config.llm_api_mode} (resolved: {self.agent.llm.api_mode})\n"
                f"- api_key: {mask_secret(self.agent.config.api_key)}\n"
                f"- temperature: {self.agent.config.temperature}\n"
                f"- local file: {self.agent.config.runtime_config_file}\n\n"
                "Commands:\n"
                "  /config wizard\n"
                "  /config set model <name>\n"
                "  /config set base_url <url>\n"
                "  /config set api_mode <auto|chat|responses>\n"
                "  /config set temperature <number>\n"
                "  /config set api_key <key>\n"
                "  /config clear api_key"
            )
            return
        if value == "wizard":
            self._start_config_wizard()
            return
        if value.startswith("set "):
            self._config_set(value.removeprefix("set ").strip())
            return
        if value.startswith("clear "):
            key = value.removeprefix("clear ").strip()
            if key not in {"api_key", "model", "base_url", "api_mode", "temperature"}:
                self._add_system("Usage: /config clear api_key|model|base_url|api_mode|temperature")
                return
            data = remove_runtime_config_keys([key], self.agent.config.runtime_config_file)
            defaults = AgentConfig(root=self.agent.config.root)
            if key == "api_key":
                self.agent.update_llm_config(api_key="")
            elif key == "model":
                self.agent.update_llm_config(model=defaults.model)
            elif key == "base_url":
                self.agent.update_llm_config(base_url=defaults.base_url)
            elif key == "api_mode":
                self.agent.update_llm_config(api_mode=defaults.llm_api_mode)
            elif key == "temperature":
                self.agent.update_llm_config(temperature=defaults.temperature)
            self._add_system(f"Cleared {key}. Remaining saved keys: {', '.join(data.keys()) or 'none'}")
            return
        self._add_system("Usage: /config | /config wizard | /config set <model|base_url|temperature|api_key> <value> | /config clear api_key")

    def _config_set(self, rest: str) -> None:
        if not rest:
            self._add_system("Usage: /config set <model|base_url|temperature|api_key> <value>")
            return
        try:
            key, raw_value = rest.split(maxsplit=1)
        except ValueError:
            self._add_system("Usage: /config set <model|base_url|temperature|api_key> <value>")
            return
        key = key.strip()
        if key not in {"api_key", "model", "base_url", "api_mode", "temperature"}:
            self._add_system("Supported keys: model, base_url, api_mode, api_key, temperature")
            return
        value: str | float = raw_value.strip()
        if key == "temperature":
            value = float(value)
        save_runtime_config({key: value}, self.agent.config.runtime_config_file)
        if key == "api_key":
            self.agent.update_llm_config(api_key=str(value))
        elif key == "model":
            self.agent.update_llm_config(model=str(value))
        elif key == "base_url":
            self.agent.update_llm_config(base_url=str(value))
        elif key == "api_mode":
            self.agent.update_llm_config(api_mode=str(value))
        else:
            self.agent.update_llm_config(temperature=float(value))
        shown = mask_secret(str(value)) if key == "api_key" else value
        self.status = f"Saved {key}."
        self._add_system(f"Saved {key}: {shown}\nEffective model: {self.agent.config.model}\nProvider: {self.agent.config.base_url}\nAPI key: {mask_secret(self.agent.config.api_key)}")

    def _start_config_wizard(self) -> None:
        fields = ["model", "base_url", "temperature", "api_key"]
        self.config_wizard = {"fields": fields, "index": 0, "values": {}}
        self.input_text = self.agent.config.model
        self.status = "Config wizard: model. Press Enter to accept/edit, Esc to cancel."
        self._add_system(
            "Provider setup wizard started.\n"
            "Edit each value in the input bar and press Enter. Leave API key empty to keep the current key.\n"
            "Secrets are masked in the TUI and saved only to the local git-ignored runtime config."
        )

    def _handle_config_wizard_input(self, value: str) -> None:
        wizard = self.config_wizard
        if wizard is None:
            return
        fields: list[str] = wizard["fields"]
        index = int(wizard["index"])
        field = fields[index]
        values: dict[str, Any] = wizard["values"]
        if field == "model":
            values[field] = value or self.agent.config.model
        elif field == "base_url":
            values[field] = value or self.agent.config.base_url
        elif field == "temperature":
            values[field] = float(value) if value else self.agent.config.temperature
        elif field == "api_key" and value:
            values[field] = value
        index += 1
        if index >= len(fields):
            self.config_wizard = None
            save_runtime_config(values, self.agent.config.runtime_config_file)
            self.agent.update_llm_config(**values)
            self._add_system(
                "Provider config saved.\n"
                f"- model: {self.agent.config.model}\n"
                f"- base_url: {self.agent.config.base_url}\n"
                f"- api_key: {mask_secret(self.agent.config.api_key)}\n"
                f"- temperature: {self.agent.config.temperature}"
            )
            self.status = "Provider config saved."
            return
        wizard["index"] = index
        next_field = fields[index]
        defaults = {
            "base_url": self.agent.config.base_url,
            "temperature": str(self.agent.config.temperature),
            "api_key": "",
        }
        self.input_text = defaults.get(next_field, "")
        self.status = f"Config wizard: {next_field}. Press Enter to continue, Esc to cancel."

    def _sanitize_display_line(self, line: str) -> str:
        if line.startswith("/config set api_key"):
            return "/config set api_key <hidden>"
        return line

    def _worker_config_wizard(self) -> None:
        # Kept as a compatibility no-op target for external tests/extensions.
        try:
            self.queue.put(("system", "Use /config wizard inside the TUI to configure provider settings."))
        except Exception as exc:
            self.queue.put(("error", f"Config wizard error: {exc}"))

    def _model_choices(self) -> list[str]:
        raw = os.getenv("EVOLVA_MODEL_CHOICES", "")
        choices = [item.strip() for item in raw.split(",") if item.strip()]
        if self.agent.config.model not in choices:
            choices.insert(0, self.agent.config.model)
        return list(dict.fromkeys(choices))

    def _next_model(self) -> str:
        choices = self._model_choices()
        if len(choices) <= 1:
            return self.agent.config.model
        current = self.agent.config.model
        idx = choices.index(current) if current in choices else -1
        return choices[(idx + 1) % len(choices)]

    def _show_recent_traces(self) -> None:
        rows = self.agent.tracer.list_runs()
        body = "\n".join(f"- {r['run_id']} status={r['status']} duration={r['duration_ms']}ms input={r['user_input']}" for r in rows) or "No traces"
        self._add_system(body)

    def _show_latest_trace_context(self) -> None:
        rows = self.agent.tracer.list_runs(limit=1)
        if not rows:
            self._add_system("No traces")
            return
        self._add_system(self.agent.tracer.render_context(rows[0]["run_id"]))

    def _worker_run_tool(self, line: str) -> None:
        try:
            rest = line.removeprefix("/run").strip()
            if not rest:
                self.queue.put(("system", "Usage: /run <tool> <json>"))
                return
            try:
                name, args_text = rest.split(maxsplit=1)
                args: dict[str, Any] = json.loads(args_text)
            except ValueError:
                parts = shlex.split(rest)
                name = parts[0]
                args = {}
            result = self.agent._call_tool(name, args)
            self.queue.put(("tool_result", (name, result.ok, result.output)))
        except Exception as exc:
            self.queue.put(("error", f"Tool error: {exc}"))

    def _worker_rewind(self, run_id: str, force: bool) -> None:
        try:
            preview = self.agent.file_checkpoints.preview(run_id)
            paths = [str(item["path"]) for item in preview["files"]]
            answer = TUIConfirmation(self).ask_request(
                {
                    "tool": "rewind",
                    "capabilities": ["write_file"],
                    "summary": f"Restore {len(paths)} file(s) from run {run_id}: {', '.join(paths)}",
                }
            )
            if answer not in {"once", "session", "automatic", "true"}:
                self.queue.put(("system", f"File rewind `{run_id}` was denied."))
                return
            report = self.agent.rewind(run_id, force=force)
            self.queue.put(("system", report.render()))
        except Exception as exc:
            self.queue.put(("error", TUIFailure.from_exception(exc, context="Rewind")))

    def _worker_loop(self, loop_id: str) -> None:
        try:
            result = LoopRunner(self.agent).run(loop_id)
            self.queue.put(("loop_result", result))
        except Exception as exc:
            self.queue.put(("error", f"Loop error: {exc}"))

    def _worker_loop_spec(self, spec: Any, session: LoopDraftSession | None = None) -> None:
        try:
            result = LoopRunner(self.agent).run(spec)
            draft_session = session or LoopDraftSession.for_agent(self.agent)
            if result.ok:
                try:
                    draft_session.mark_completed()
                except Exception:
                    pass
            else:
                try:
                    draft_session.restore_ready()
                except Exception:
                    pass
            self.queue.put(("loop_result", result))
        except Exception as exc:
            if session is not None:
                try:
                    session.restore_ready()
                except Exception:
                    pass
            self.queue.put(("error", f"Loop error: {exc}"))

    def _worker_workflow(self, path: str) -> None:
        try:
            output = WorkflowEngine(self.agent).run_file(self.agent.sandbox.resolve(path))
            body = "\n".join(output.logs)
            body += f"\nWorkflow {output.workflow_id}: {'ok' if output.ok else 'failed'}"
            self.queue.put(("system", body.strip()))
        except Exception as exc:
            self.queue.put(("error", f"Workflow error: {exc}"))

    def _drain_queue(self) -> None:
        while True:
            try:
                kind, payload = self.queue.get_nowait()
            except Empty:
                break
            if kind == "agent_result":
                result: TurnResult = payload
                if result.tool_logs:
                    self.tool_logs.extend(result.tool_logs)
                self._add_agent(result.answer)
                self.last_failed_input = ""
                self.current_stream_text = ""
                self._finish_active()
            elif kind == "agent_stream_reset":
                self.current_stream_text = ""
            elif kind == "agent_delta":
                self.current_stream_text = (self.current_stream_text + str(payload))[-20_000:]
                self.status = "Streaming response..."
            elif kind == "agent_event":
                rendered = str(payload)
                self.tool_logs.append(rendered)
                self.status = rendered[:160]
            elif kind == "doctor_result":
                report: dict[str, Any] = payload
                request_id = str(report.get("request_id") or "not returned")
                response_model = str(report.get("response_model") or report.get("model") or "unknown")
                self._add_system(
                    "Provider preflight passed\n"
                    f"- endpoint: {report.get('endpoint', '')}\n"
                    f"- mode/model: {report.get('mode', '')} / {response_model}\n"
                    f"- latency: {report.get('latency_ms', 0)}ms\n"
                    f"- request_id: {request_id}"
                )
                self.agent.tracer.event(
                    "provider_probe",
                    {"ok": True, "mode": report.get("mode"), "latency_ms": report.get("latency_ms", 0)},
                )
                self.doctor_running = False
                if not self.busy:
                    self.status = "Ready"
            elif kind == "doctor_error":
                failure = payload if isinstance(payload, TUIFailure) else TUIFailure.from_exception(RuntimeError(str(payload)))
                self._add_error("Provider preflight failed\n" + failure.render() + "\nActions: /doctor · /config wizard")
                self.agent.tracer.event(
                    "provider_probe",
                    {"ok": False, "kind": failure.kind, "status_code": failure.status_code},
                )
                self.doctor_running = False
                if not self.busy:
                    self.status = f"{failure.kind.upper()} ERROR"
            elif kind == "tool_result":
                name, ok, output = payload
                prefix = f"TOOL {name} -> ok={ok}"
                self.tool_logs.append(prefix + "\n" + output)
                self._add_system(prefix + "\n" + output)
                self._finish_active()
            elif kind == "loop_result":
                rendered = render_loop_result(payload)
                self.tool_logs.append(rendered)
                self._add_system(rendered)
                self._finish_active()
            elif kind == "system":
                self._add_system(str(payload))
                self._finish_active()
            elif kind == "error":
                failure = payload if isinstance(payload, TUIFailure) else TUIFailure.from_exception(RuntimeError(str(payload)))
                self.last_failed_input = failure.prompt or self.last_failed_input
                partial = self._visible_stream_text()
                suffix = f"\n\nPartial response:\n{partial}" if partial else ""
                self._add_error(failure.render() + suffix)
                self.current_stream_text = ""
                self.busy = False
                self.current_cancellation = None
                self.active_input = ""
                self.run_started_at = None
                self.status = "Error" if failure.kind == "runtime" else f"{failure.kind.upper()} ERROR"
                self._start_next_queued()

    def _add_user(self, text: str) -> None:
        self.messages.append(ChatLine("You", text, self._now()))

    def _add_agent(self, text: str) -> None:
        self.messages.append(ChatLine("Agent", text, self._now()))

    def _add_system(self, text: str) -> None:
        self.messages.append(ChatLine("System", text, self._now()))

    def _add_error(self, text: str) -> None:
        self.messages.append(ChatLine("Error", text, self._now()))

    def _visible_stream_text(self) -> str:
        text = self.current_stream_text.lstrip()
        if not text or text.startswith("{") or text.startswith("```json"):
            return ""
        return self.current_stream_text

    def _now(self) -> str:
        return time.strftime("%H:%M:%S")

    def _draw(self) -> None:
        stdscr = self.stdscr
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < 10 or w < 50:
            stdscr.addnstr(0, 0, "Terminal too small for Evolva Workbench", max(0, w - 1))
            stdscr.refresh()
            return

        input_h = 3
        status_h = 1
        title_h = 7
        body_h = h - input_h - status_h - title_h
        tool_w = min(42, max(32, w // 3)) if self.show_tools and self.tool_logs and w >= 120 else 0
        chat_w = w - tool_w

        self._draw_title(0, w)
        self._draw_chat(title_h, 0, body_h, chat_w)
        if tool_w:
            self._draw_tools(title_h, chat_w, body_h, tool_w)
        self._draw_status(h - input_h - status_h, w)
        self._draw_input(h - input_h, w)
        stdscr.refresh()

    def _draw_title(self, y: int, w: int) -> None:
        icon = [
            "╭───────●",
            "│  ╭───●",
            "│  ╰───●",
            "●──╮",
            "│  ╰───●",
            "╰───────●",
        ]
        brand_x = 2 if w >= 72 else 1
        text_x = 20 if w >= 72 else 14
        version = self._project_version()
        model = self._model_label()
        provider = self._provider_label()
        cwd = self._path_label(max(12, w - text_x - 2))
        title = "E V O L A  Agent Workbench"
        subtitle = f"v{version} · " + (f"{provider}_{model}" if provider != "local rule-mode" else "local_rule-mode")
        for idx, row in enumerate(icon):
            self.stdscr.addnstr(y + idx, brand_x, row[: max(1, w - brand_x - 1)], max(1, w - brand_x - 1), self._color(8, curses.A_BOLD))
        self.stdscr.addnstr(y + 1, text_x, title[: max(1, w - text_x - 1)], max(1, w - text_x - 1), self._color(8, curses.A_BOLD))
        self.stdscr.addnstr(y + 2, text_x, subtitle[: max(1, w - text_x - 1)], max(1, w - text_x - 1), self._color(7))
        self.stdscr.addnstr(y + 3, text_x, cwd[: max(1, w - text_x - 1)], max(1, w - text_x - 1), self._color(7))
        self.stdscr.addnstr(y + 6, 0, "─" * max(0, w - 1), w - 1, self._color(8))

    def _draw_chat(self, y: int, x: int, h: int, w: int) -> None:
        lines: list[tuple[str, int]] = []
        for msg in self.messages:
            color = self._role_color(msg.role)
            prefix = self._role_label(msg.role)
            wrapped = self._wrap(msg.text, max(10, w - len(prefix) - 2))
            for idx, part in enumerate(wrapped):
                lines.append(((prefix if idx == 0 else " " * len(prefix)) + part, color))
            lines.append(("", 0))
        if not lines:
            self._draw_empty_chat(y, x, h, w)
            return
        visible = lines[max(0, len(lines) - h - self.scroll) : max(0, len(lines) - self.scroll) if self.scroll else len(lines)]
        start = max(0, h - len(visible))
        for idx, (line, color) in enumerate(visible[-h:]):
            attr = self._color(color) if color else curses.A_NORMAL
            self.stdscr.addnstr(y + start + idx, x, line.ljust(w), w - 1, attr)
        if self.scroll:
            marker = f"-- scrolled {self.scroll} --"
            self.stdscr.addnstr(y, x + max(0, w - len(marker) - 1), marker, len(marker), self._color(3))

    def _draw_tools(self, y: int, x: int, h: int, w: int) -> None:
        for row in range(h):
            self._safe_addch(y + row, x, getattr(curses, "ACS_VLINE", "│"), self._color(6))
        title = " Trace / Tool Stream "
        self.stdscr.addnstr(y, x + 2, title.ljust(w - 3), w - 3, self._color(4, curses.A_BOLD))
        raw_lines: list[str] = []
        for log in self.tool_logs[-20:]:
            raw_lines.extend(self._wrap(log, max(10, w - 3)))
            raw_lines.append("-" * max(1, w - 3))
        if not raw_lines:
            raw_lines = ["No tool calls yet.", "", "Run /tools, /mcp, /repo", "or ask Evolva to act."]
        visible = raw_lines[-(h - 1) :]
        for i, line in enumerate(visible, start=1):
            self.stdscr.addnstr(y + i, x + 2, line.ljust(w - 3), w - 3, self._color(4 if self.tool_logs else 7))

    def _draw_status(self, y: int, w: int) -> None:
        state = "THINKING" if self.busy else "READY"
        if self.status and self.status not in {"Ready", "ready", ""}:
            state = self.status
        line = "  " + self._render_status(state, max(0, w - 3), show_tools=self.show_tools)
        self.stdscr.addnstr(y, 0, line.ljust(max(0, w - 1)), max(0, w - 1), self._color(7))

    def _draw_input(self, y: int, w: int) -> None:
        self.stdscr.addnstr(y, 0, "─" * max(0, w - 1), w - 1, self._color(7))
        prompt = "You › "
        self.stdscr.addnstr(y + 1, 1, prompt, max(1, w - 2), self._color(8, curses.A_BOLD))
        width = max(1, w - len(prompt) - 1)
        display = self.input_text[-width:]
        placeholder = "What's on your mind?" if not display else display
        if self.config_wizard is not None and self.config_wizard["fields"][self.config_wizard["index"]] == "api_key" and display:
            placeholder = "*" * min(len(display), width)
        attr = curses.A_NORMAL if display else self._color(7)
        self.stdscr.addnstr(y + 1, 1 + len(prompt), placeholder.ljust(width), width, attr)
        self.stdscr.move(y + 1, min(w - 2, 1 + len(prompt) + len(display)))
        self.stdscr.addnstr(y + 2, 0, "─" * max(0, w - 1), w - 1, self._color(7))

    def _wrap(self, text: str, width: int) -> list[str]:
        out: list[str] = []
        for raw in text.splitlines() or [""]:
            if not raw:
                out.append("")
                continue
            out.extend(textwrap.wrap(raw, width=width, replace_whitespace=False, drop_whitespace=False) or [raw[:width]])
        return out

    def _role_color(self, role: str) -> int:
        return {"You": 7, "Agent": 8, "System": 7, "Error": 5}.get(role, 0)

    def _role_label(self, role: str) -> str:
        return {"You": "❯ ", "Agent": "⏺ ", "System": "• ", "Error": "✕ "}.get(role, f"{role.upper()} ")

    def _draw_empty_chat(self, y: int, x: int, h: int, w: int) -> None:
        if h <= 3 or w <= 70:
            return
        hero = "Evolva is a local-first Agent Harness. Start with /config wizard, /repo build, /dream, or /help."
        hint = "F4 config · F2 model · ^R trace · ^X context · ^T tools · /help"
        self.stdscr.addnstr(y + max(1, h // 2 - 1), x + 2, hero[: max(1, w - 4)], max(1, w - 4), self._color(8, curses.A_BOLD))
        self.stdscr.addnstr(y + h - 1, x + 2, hint[: max(1, w - 4)], max(1, w - 4), self._color(7))

    def _safe_addch(self, y: int, x: int, ch: Any, attr: int = 0) -> None:
        try:
            self.stdscr.addch(y, x, ch, attr)
        except curses.error:
            pass

    def _project_version(self) -> str:
        if self._cached_version is not None:
            return self._cached_version
        try:
            self._cached_version = importlib.metadata.version("evolva")
        except importlib.metadata.PackageNotFoundError:
            self._cached_version = "0.1.0"
        return self._cached_version

    def _provider_label(self) -> str:
        if not self.agent.llm.available:
            return "local rule-mode"
        base_url = self.agent.config.base_url.rstrip("/")
        if "openai" in base_url.lower():
            return "openai"
        if "ark" in base_url.lower() or "volc" in base_url.lower():
            return "ark"
        return base_url.split("//")[-1].split("/")[0] or "provider"

    def _model_label(self) -> str:
        return self.agent.config.model if self.agent.llm.available else "rule-mode"

    def _path_label(self, width: int) -> str:
        path = str(self.agent.config.root)
        home = os.path.expanduser("~")
        if path.startswith(home):
            path = "~" + path[len(home):]
        if len(path) <= width:
            return path
        return "…" + path[-max(1, width - 1):]

    def _token_estimate(self) -> int:
        usage = getattr(self.agent, "last_llm_usage", {})
        if isinstance(usage, dict):
            exact = usage.get("total_tokens")
            if not isinstance(exact, (int, float)):
                input_tokens = usage.get("input_tokens", usage.get("prompt_tokens", 0))
                output_tokens = usage.get("output_tokens", usage.get("completion_tokens", 0))
                if isinstance(input_tokens, (int, float)) and isinstance(output_tokens, (int, float)):
                    exact = input_tokens + output_tokens
            if isinstance(exact, (int, float)) and exact > 0:
                return int(exact)
        text = "\n".join(msg.text for msg in self.messages) + "\n" + self.input_text
        # Fast local approximation until the provider returns exact usage.
        return max(0, len(text) // 4)

    def _git_status(self) -> tuple[str, bool]:
        now = time.monotonic()
        if now - self._git_cache_at >= 2.0 and not self._git_refreshing:
            self._git_refreshing = True
            self._git_cache_at = now
            threading.Thread(target=self._refresh_git_status, daemon=True).start()
        return self._git_cache

    def _refresh_git_status(self) -> None:
        try:
            proc = subprocess.run(
                ["git", "-C", str(self.agent.config.root), "status", "--short", "--branch", "--untracked-files=normal"],
                text=True,
                capture_output=True,
                timeout=1.0,
                check=False,
            )
            lines = proc.stdout.splitlines() if proc.returncode == 0 else []
            if not lines or not lines[0].startswith("## "):
                self._git_cache = ("no-git", False)
            else:
                branch = lines[0][3:].split("...", 1)[0]
                for prefix in ("No commits yet on ", "Initial commit on "):
                    if branch.startswith(prefix):
                        branch = branch.removeprefix(prefix)
                self._git_cache = (branch.strip() or "detached", len(lines) > 1)
        except (OSError, subprocess.SubprocessError):
            self._git_cache = ("git?", False)
        finally:
            self._git_cache_at = time.monotonic()
            self._git_refreshing = False

    def _context_percent(self) -> int:
        used = sum(len(str(message.get("content", ""))) for message in self.agent.history[-8:])
        limit = max(1, int(self.agent.config.prompt_history_max_chars))
        return min(100, int(used * 100 / limit))

    def _estimated_cost(self) -> float:
        usage = self.agent.last_llm_usage if isinstance(self.agent.last_llm_usage, dict) else {}
        input_tokens = float(usage.get("input_tokens", usage.get("prompt_tokens", 0)) or 0)
        output_tokens = float(usage.get("output_tokens", usage.get("completion_tokens", 0)) or 0)
        return (
            input_tokens * self.agent.config.llm_input_cost_per_million
            + output_tokens * self.agent.config.llm_output_cost_per_million
        ) / 1_000_000

    def _render_status(self, state: str, width: int, *, show_tools: bool) -> str:
        branch, dirty = self._git_status()
        session = self.agent.active_session.name.replace("·", "-")[:14]
        model = self._model_label()[:20]
        segments = [
            state[:24],
            f"perm:{self.permission_mode.value}",
            f"git:{branch[:16]}{'*' if dirty else ''}",
            f"s:{session}",
            f"m:{model}",
            f"ctx:{self._context_percent()}%",
        ]
        if self.busy and self.run_started_at is not None:
            segments.append(f"run:{max(0, int(time.monotonic() - self.run_started_at))}s")
        segments.extend([f"q:{len(self.pending_inputs)}", f"{self._token_estimate()} tok", f"tools:{'on' if show_tools else 'off'}"])
        cost = self._estimated_cost()
        if cost > 0:
            segments.append(f"${cost:.4f}")
        for prefix in ("s:", "git:", "ctx:", "$"):
            if len(" · ".join(segments)) <= width:
                break
            segments = [segment for segment in segments if not segment.startswith(prefix)]
        rendered = " · ".join(segments)
        if len(rendered) > width:
            rendered = rendered[: max(0, width - 1)] + ("…" if width else "")
        return rendered


if TEXTUAL_AVAILABLE:

    class EvolvaLog(RichLog):  # type: ignore[misc]
        """Scrollable transcript panel; printable keys are routed back to input."""

        can_focus = True

    class EvolvaInput(Static):  # type: ignore[misc]
        """IME-safe multiline command editor with deterministic local state."""

        can_focus = True

        DEFAULT_CSS = (
            """
            EvolvaInput {
                color: #F3E8D0;
                background: #0C0B09;
                border: round #D9B762;
                height: auto;
                min-height: 3;
                max-height: 6;
                width: 100%;
                padding: 0 2;
            }
            EvolvaInput:focus {
                color: #FFF5DB;
                background: #0C0B09;
                border: round #F2C96B;
            }
            """
        )

        class Submitted(Message):  # type: ignore[misc]
            """Posted when the user presses Enter in EvolvaInput."""

            def __init__(self, input_widget: "EvolvaInput", value: str):
                super().__init__()
                self.input = input_widget
                self.value = value

        class Changed(Message):  # type: ignore[misc]
            def __init__(self, input_widget: "EvolvaInput", value: str):
                super().__init__()
                self.input = input_widget
                self.value = value

        class CompletionRequested(Message):  # type: ignore[misc]
            def __init__(self, input_widget: "EvolvaInput", value: str):
                super().__init__()
                self.input = input_widget
                self.value = value

        def __init__(self, placeholder: str = "", **kwargs: Any):
            super().__init__("", **kwargs)
            self.placeholder = placeholder
            self.value = ""
            self.cursor_position = 0
            self.cursor_visible = True
            self.history: list[str] = []
            self.history_index: int | None = None
            self.history_draft = ""
            self._undo: list[tuple[str, int]] = []

        def on_mount(self) -> None:
            self._render_value()

        def watch_has_focus(self, has_focus: bool) -> None:
            self._render_value()

        async def _on_key(self, event: Any) -> None:
            character = getattr(event, "character", None)
            key = getattr(event, "key", "")
            try:
                host_app = self.app
            except Exception:
                host_app = None
            runtime = getattr(host_app, "runtime", None)
            if runtime is not None and runtime.confirmation_event is not None:
                answer = character or (key if len(key) == 1 else "")
                if answer.lower() in {"y", "a", "n"} or key in {"escape", "enter"}:
                    scope = "once" if answer.lower() == "y" else "session" if answer.lower() == "a" else "deny"
                    runtime.resolve_approval(scope)
                    event.stop()
                    event.prevent_default()
                    return
            if key in {"shift+tab", "backtab"}:
                action = getattr(host_app, "action_cycle_permissions", None)
                if callable(action):
                    action()
                    event.stop()
                    event.prevent_default()
                    return
            if key in {"ctrl+j", "shift+enter"}:
                event.stop()
                event.prevent_default()
                self.insert_text("\n")
                return
            if key == "enter" or character in {"\n", "\r"}:
                event.stop()
                event.prevent_default()
                value = self.value
                self.value = ""
                self.cursor_position = 0
                self.history_index = None
                self.history_draft = ""
                self._undo.clear()
                self._render_value()
                self._post_changed()
                self.post_message(self.Submitted(self, value))
                return
            if key in {"backspace", "ctrl+h"} or character in {"\b", "\x7f"}:
                event.stop()
                event.prevent_default()
                if self.cursor_position > 0:
                    self._remember_undo()
                    self.value = self.value[: self.cursor_position - 1] + self.value[self.cursor_position :]
                    self.cursor_position -= 1
                    self._changed()
                return
            if key == "delete":
                event.stop()
                event.prevent_default()
                if self.cursor_position < len(self.value):
                    self._remember_undo()
                    self.value = self.value[: self.cursor_position] + self.value[self.cursor_position + 1 :]
                    self._changed()
                return
            if key in {"left", "ctrl+b"}:
                self.cursor_position = max(0, self.cursor_position - 1)
                self._consume_and_render(event)
                return
            if key in {"right", "ctrl+f"}:
                self.cursor_position = min(len(self.value), self.cursor_position + 1)
                self._consume_and_render(event)
                return
            if key in {"home", "ctrl+a"}:
                line_start = self.value.rfind("\n", 0, self.cursor_position) + 1
                self.cursor_position = line_start
                self._consume_and_render(event)
                return
            if key in {"end", "ctrl+e"}:
                line_end = self.value.find("\n", self.cursor_position)
                self.cursor_position = len(self.value) if line_end < 0 else line_end
                self._consume_and_render(event)
                return
            if key == "ctrl+left":
                self.cursor_position = self._previous_word(self.cursor_position)
                self._consume_and_render(event)
                return
            if key == "ctrl+right":
                self.cursor_position = self._next_word(self.cursor_position)
                self._consume_and_render(event)
                return
            if key == "ctrl+w":
                event.stop()
                event.prevent_default()
                start = self._previous_word(self.cursor_position)
                if start != self.cursor_position:
                    self._remember_undo()
                    self.value = self.value[:start] + self.value[self.cursor_position :]
                    self.cursor_position = start
                    self._changed()
                return
            if key == "ctrl+u":
                event.stop()
                event.prevent_default()
                start = self.value.rfind("\n", 0, self.cursor_position) + 1
                if start != self.cursor_position:
                    self._remember_undo()
                    self.value = self.value[:start] + self.value[self.cursor_position :]
                    self.cursor_position = start
                    self._changed()
                return
            if key == "ctrl+k":
                event.stop()
                event.prevent_default()
                end = self.value.find("\n", self.cursor_position)
                end = len(self.value) if end < 0 else end
                if end != self.cursor_position:
                    self._remember_undo()
                    self.value = self.value[: self.cursor_position] + self.value[end:]
                    self._changed()
                return
            if key == "ctrl+z":
                event.stop()
                event.prevent_default()
                if self._undo:
                    self.value, self.cursor_position = self._undo.pop()
                    self._changed()
                return
            if key == "up":
                self._history_up()
                self._consume_and_render(event)
                return
            if key == "down":
                self._history_down()
                self._consume_and_render(event)
                return
            if key == "tab":
                event.stop()
                event.prevent_default()
                self.post_message(self.CompletionRequested(self, self.value))
                return
            if key == "escape":
                event.stop()
                event.prevent_default()
                if self.value:
                    self._remember_undo()
                    self.value = ""
                    self.cursor_position = 0
                    self.history_index = None
                    self._changed()
                return
            text = character if character and character.isprintable() else key if len(key) == 1 and key.isprintable() else ""
            if text:
                event.stop()
                event.prevent_default()
                self.insert_text(text)

        def set_value(self, value: str, *, cursor: int | None = None) -> None:
            """Set the visible command value."""

            self.value = value
            self.cursor_position = len(value) if cursor is None else max(0, min(len(value), cursor))
            self.history_index = None
            self._changed()

        def insert_text(self, text: str) -> None:
            if not text:
                return
            self._remember_undo()
            self.value = self.value[: self.cursor_position] + text + self.value[self.cursor_position :]
            self.cursor_position += len(text)
            self.history_index = None
            self._changed()

        def push_history(self, value: str) -> None:
            value = value.strip()
            if value and (not self.history or self.history[-1] != value):
                self.history.append(value)
                del self.history[:-200]
            self.history_index = None
            self.history_draft = ""

        def _history_up(self) -> None:
            if not self.history:
                return
            if self.history_index is None:
                self.history_draft = self.value
                self.history_index = len(self.history) - 1
            else:
                self.history_index = max(0, self.history_index - 1)
            self.value = self.history[self.history_index]
            self.cursor_position = len(self.value)

        def _history_down(self) -> None:
            if self.history_index is None:
                return
            self.history_index += 1
            if self.history_index >= len(self.history):
                self.history_index = None
                self.value = self.history_draft
            else:
                self.value = self.history[self.history_index]
            self.cursor_position = len(self.value)

        def _remember_undo(self) -> None:
            self._undo.append((self.value, self.cursor_position))
            del self._undo[:-100]

        def _previous_word(self, position: int) -> int:
            while position > 0 and self.value[position - 1].isspace():
                position -= 1
            while position > 0 and not self.value[position - 1].isspace():
                position -= 1
            return position

        def _next_word(self, position: int) -> int:
            while position < len(self.value) and not self.value[position].isspace():
                position += 1
            while position < len(self.value) and self.value[position].isspace():
                position += 1
            return position

        def _consume_and_render(self, event: Any) -> None:
            event.stop()
            event.prevent_default()
            self._render_value()

        def _changed(self) -> None:
            self._render_value()
            self._post_changed()

        def _post_changed(self) -> None:
            if self.is_mounted:
                self.post_message(self.Changed(self, self.value))

        def _render_value(self) -> None:
            if self.value:
                before = self.value[: self.cursor_position].replace("[", "\\[")
                after = self.value[self.cursor_position :].replace("[", "\\[")
                content = f"[bold #FFF5DB]You ›[/] {before}[reverse #F2C96B] [/]{after}"
            elif self.has_focus:
                content = f"[dim]{self.placeholder}[/] [#F2C96B]▌[/]"
            else:
                content = f"[dim]{self.placeholder}[/]"
            self.update(content, layout=False)

    class EvolvaTextualApp(App):  # type: ignore[misc]
        """Textual-powered Evolva workbench.

        The app reuses the same EvolvaTUI command/runtime layer while replacing
        ad-hoc terminal printing with a proper panel layout and key bindings.
        """

        AUTO_FOCUS = "#input"

        CSS = """
        Screen {
            background: #050402;
            color: #E8E0D0;
        }
        #shell {
            height: 100%;
            padding: 0 1;
        }
        #brand {
            height: 3;
            border: round #D9B762;
            padding: 0 1;
            background: #0C0B09;
            color: #D9B762;
        }
        #main {
            height: 1fr;
        }
        #chat_panel {
            width: 2fr;
            border: round #3A2A10;
            background: #0A0A09;
        }
        #chat_panel.hidden {
            display: none;
        }
        #tool_panel {
            width: 1fr;
            border: round #3A2A10;
            background: #0A0A09;
            margin-left: 1;
        }
        #tool_panel.hidden {
            display: none;
        }
        .panel_title {
            color: #D9B762;
            text-style: bold;
            padding: 0 1;
        }
        EvolvaLog {
            padding: 0 1;
            scrollbar-color: #D9B762;
            scrollbar-background: #11100D;
        }
        #streaming_answer {
            height: auto;
            max-height: 8;
            padding: 0 1;
            border-left: heavy #D9B762;
            background: #0C0B09;
            color: #FFF5DB;
        }
        #streaming_answer.hidden {
            display: none;
        }
        #status {
            height: 1;
            color: #A7A096;
        }
        #approval {
            height: auto;
            max-height: 5;
            padding: 0 1;
            border-left: heavy #F2C96B;
            background: #1A1307;
            color: #FFF5DB;
        }
        #approval.hidden {
            display: none;
        }
        #command_palette {
            height: auto;
            max-height: 7;
            padding: 0 2;
            border-left: heavy #6C5A34;
            background: #0C0B09;
            color: #D8D0BF;
        }
        #command_palette.hidden {
            display: none;
        }
        #thinking {
            height: 2;
            padding: 0 1;
            border-left: heavy #D9B762;
            background: #0C0B09;
            color: #D9B762;
        }
        #thinking.hidden {
            height: 0;
            min-height: 0;
            margin: 0;
            padding: 0;
            border: none;
        }
        #input {
            border: round #D9B762;
            background: #0C0B09;
            color: #FFF5DB;
        }
        """

        BINDINGS = [
            Binding("ctrl+c", "interrupt", "Cancel"),
            Binding("ctrl+d", "request_exit", "Exit"),
            Binding("f2", "model", "Model"),
            Binding("f4", "config", "Config"),
            Binding("ctrl+r", "traces", "Traces"),
            Binding("ctrl+x", "context", "Context"),
            Binding("ctrl+t", "toggle_tools", "Tools"),
            Binding("shift+tab", "cycle_permissions", "Permissions"),
            Binding("pageup", "chat_page_up", "Older"),
            Binding("pagedown", "chat_page_down", "Newer"),
        ]

        THINKING_FRAMES = ("✢", "✣", "✤", "✥", "✦", "✧", "✶", "✷", "✸", "✹", "✺", "✽")
        THINKING_MESSAGES = (
            "Working on the next step...",
            "Reasoning over context...",
            "Planning tool strategy...",
            "Checking memory and skills...",
            "Updating trace context...",
            "Evaluating the response path...",
        )

        def __init__(self, assume_yes: bool = False, show_tools: bool = True, config: AgentConfig | None = None):
            super().__init__()
            self.runtime = EvolvaTUI(assume_yes=assume_yes, show_tools=show_tools, config=config)
            self.show_tools = show_tools
            self._printed_messages = 0
            self._spinner_tick = 0
            self._thinking_started_at: float | None = None
            self._last_tool_log: str | None = None
            self._rendered_tool_logs = 0
            self._compact_layout = False
            self._compact_tool_view = False
            self._exit_armed_until = 0.0

        def compose(self) -> ComposeResult:
            with Container(id="shell"):
                yield Header(show_clock=True)
                yield Static(self._brand_text(), id="brand")
                with Horizontal(id="main"):
                    with Vertical(id="chat_panel"):
                        yield Static("Conversation", classes="panel_title")
                        yield Static("", id="streaming_answer", classes="hidden")
                        yield EvolvaLog(id="chat", wrap=True, highlight=True, markup=True)
                    with Vertical(id="tool_panel", classes="" if self.show_tools else "hidden"):
                        yield Static("Trace / Tool Stream", classes="panel_title")
                        yield EvolvaLog(id="tools", wrap=True, highlight=True, markup=True)
                yield Static("", id="thinking", classes="hidden")
                yield Static("", id="approval", classes="hidden")
                yield Static("", id="command_palette", classes="hidden")
                yield Static("", id="status")
                yield EvolvaInput(placeholder="You › ask Evolva, or type /help", id="input")
                yield Footer()

        def on_mount(self) -> None:
            self.title = "Evolva"
            self.sub_title = "Agent Workbench"
            input_widget = self.query_one("#input", EvolvaInput)
            self.set_focus(input_widget)
            input_widget.focus()
            self.call_after_refresh(input_widget.focus)
            self._apply_responsive_layout()
            self._write_chat("[dim]Evolva is ready. Use /config wizard, /repo build, /dream, /loop, /trace, or /help.[/]")
            if not self.runtime.agent.llm.available:
                self._write_chat("[dim]local mode · configure a provider with /config wizard or F4.[/]")
            self.set_interval(0.1, self._drain_runtime_queue)
            self._refresh_status()

        def on_resize(self, _event: Any) -> None:
            self._apply_responsive_layout()

        async def on_key(self, event: Any) -> None:
            """Keep typing routed to the command line even if a panel gets focus.

            Real terminals can focus Textual's scrollable log widgets before the
            custom input has focus, which makes CJK IME commits appear to vanish.
            Evolva treats normal printable text and line-editing keys as command
            input unless the input already handled them.
            """

            input_widget = self.query_one("#input", EvolvaInput)
            if self.runtime.confirmation_event is not None:
                key = getattr(event, "key", "")
                character = getattr(event, "character", None)
                answer = character or (key if len(key) == 1 else "")
                if answer.lower() in {"y", "a", "n"} or key in {"escape", "enter"}:
                    scope = "once" if answer.lower() == "y" else "session" if answer.lower() == "a" else "deny"
                    self.runtime.resolve_approval(scope)
                    event.stop()
                    event.prevent_default()
                    self._refresh_status()
                    return
            if self.focused is input_widget:
                return
            key = getattr(event, "key", "")
            character = getattr(event, "character", None)
            is_input_key = (
                key in {"enter", "ctrl+j", "backspace", "ctrl+h", "escape"}
                or character in {"\n", "\r", "\b", "\x7f"}
                or bool(character and character.isprintable())
                or bool(len(key) == 1 and key.isprintable())
            )
            if not is_input_key or key.startswith("ctrl+") and key not in {"ctrl+j", "ctrl+h"}:
                return
            input_widget.focus()
            await input_widget._on_key(event)

        async def on_paste(self, event: Any) -> None:
            """Paste committed text into the command line, preserving Unicode."""

            text = getattr(event, "text", "")
            if not text:
                return
            input_widget = self.query_one("#input", EvolvaInput)
            input_widget.focus()
            input_widget.insert_text(text.replace("\r\n", "\n").replace("\r", "\n"))
            event.stop()
            event.prevent_default()

        def on_evolva_input_changed(self, event: EvolvaInput.Changed) -> None:
            self._refresh_command_palette(event.value)

        def on_evolva_input_completion_requested(self, event: EvolvaInput.CompletionRequested) -> None:
            value = event.value
            if not value.startswith("/") or " " in value:
                return
            matches = [item for item in SLASH_COMMANDS if item.name.startswith(value)]
            if len(matches) == 1:
                item = matches[0]
                event.input.set_value(item.name + (" " if item.takes_argument else ""))
            elif matches:
                common = os.path.commonprefix([item.name for item in matches])
                if len(common) > len(value):
                    event.input.set_value(common)
                self._refresh_command_palette(event.input.value)

        def on_evolva_input_submitted(self, event: EvolvaInput.Submitted) -> None:
            line = event.value.strip()
            if not line:
                return
            if self.runtime.confirmation_event is not None:
                scope = "once" if line.lower() in {"y", "yes"} else "session" if line.lower() in {"a", "always"} else "deny"
                self.runtime.resolve_approval(scope)
                self._refresh_status()
                return
            if line in {"/exit", "/quit"}:
                self.action_request_exit()
                return
            input_widget = self.query_one("#input", EvolvaInput)
            input_widget.push_history(self.runtime._sanitize_display_line(line))
            self._refresh_command_palette("")
            if self.runtime.config_wizard is not None:
                wizard = self.runtime.config_wizard
                fields = wizard.get("fields", [])
                index = int(wizard.get("index", 0))
                field = fields[index] if index < len(fields) else ""
                shown = "<hidden>" if field == "api_key" and line else line
                self._write_chat(f"[bold white]You ›[/] {shown}")
                self.runtime._handle_config_wizard_input(line)
                input_widget.set_value(self.runtime.input_text)
                self._flush_runtime_messages()
                self._refresh_status()
                return
            if self.runtime.busy:
                if line == "/cancel":
                    self.runtime.cancel_active()
                    self._refresh_status()
                    return
                if line.startswith("/queue"):
                    self.runtime._handle_command(line)
                    self._flush_runtime_messages()
                    self._refresh_status()
                    return
                depth = self.runtime.enqueue_input(line)
                self._write_chat(
                    f"[bold white]You ›[/] {self.runtime._sanitize_display_line(line)} "
                    f"[dim](queued #{depth})[/]"
                )
                self._refresh_status()
                return
            self._write_chat(f"[bold white]You ›[/] {self.runtime._sanitize_display_line(line)}")
            if line == "/config wizard":
                self.runtime._handle_config_command("wizard")
                input_widget.set_value(self.runtime.input_text)
                self._flush_runtime_messages()
                self._refresh_status()
                return
            if line.startswith("/"):
                self.runtime._handle_command(line)
                self._drain_runtime_queue()
                self._flush_runtime_messages()
                self._refresh_status()
                return
            self.runtime.busy = True
            self.runtime.status = "thinking"
            self._refresh_status()
            self.runtime._launch_chat(line)

        def action_model(self) -> None:
            self.query_one("#input", EvolvaInput).set_value("/model ")
            self.query_one("#input", EvolvaInput).focus()

        def action_config(self) -> None:
            self.query_one("#input", EvolvaInput).set_value("/config wizard")
            self.query_one("#input", EvolvaInput).focus()

        def action_traces(self) -> None:
            self.runtime._show_recent_traces()
            self._flush_runtime_messages()

        def action_context(self) -> None:
            self.runtime._show_latest_trace_context()
            self._flush_runtime_messages()

        def action_toggle_tools(self) -> None:
            if self._compact_layout:
                self._compact_tool_view = not self._compact_tool_view
            else:
                self.show_tools = not self.show_tools
                self.runtime.show_tools = self.show_tools
            self._apply_responsive_layout()
            self._refresh_status()

        def action_cancel(self) -> None:
            self.runtime.cancel_active()
            self._flush_runtime_messages()
            self._refresh_status()

        def action_interrupt(self) -> None:
            editor = self.query_one("#input", EvolvaInput)
            if self.runtime.busy:
                self.runtime.cancel_active()
                self._flush_runtime_messages()
            elif editor.value:
                editor.set_value("")
                self.runtime.status = "Draft cleared."
            else:
                self.runtime.status = "No active run. Use Ctrl+D or /exit to leave."
            self._refresh_status()

        def action_request_exit(self) -> None:
            editor = self.query_one("#input", EvolvaInput)
            has_work = self.runtime.busy or bool(editor.value) or bool(self.runtime.pending_inputs)
            now = time.monotonic()
            if has_work and now > self._exit_armed_until:
                self._exit_armed_until = now + 3.0
                self.runtime.status = "Unsaved input or work is active. Press Ctrl+D or /exit again to exit."
                self._write_chat("[yellow]Exit not confirmed: active work, a draft, or queued input would be abandoned.[/]")
                self._refresh_status()
                return
            self.exit()

        def action_cycle_permissions(self) -> None:
            mode = self.runtime.set_permission_mode(self.runtime.permission_mode.next())
            self._write_chat(f"[dim]Permission mode: {mode.value}[/]")
            self._refresh_status()

        def action_chat_page_up(self) -> None:
            target = "#tools" if self._compact_layout and self._compact_tool_view else "#chat"
            self.query_one(target, EvolvaLog).scroll_page_up(animate=False)

        def action_chat_page_down(self) -> None:
            target = "#tools" if self._compact_layout and self._compact_tool_view else "#chat"
            self.query_one(target, EvolvaLog).scroll_page_down(animate=False)

        def _apply_responsive_layout(self) -> None:
            compact = self.size.width < 100 or self.size.height < 28
            if not compact:
                self._compact_tool_view = False
            self._compact_layout = compact
            self.query_one("#chat_panel").set_class(compact and self._compact_tool_view, "hidden")
            self.query_one("#tool_panel").set_class(
                (compact and not self._compact_tool_view) or (not compact and not self.show_tools),
                "hidden",
            )
            self.query_one("#brand", Static).update(self._brand_text())

        def _refresh_command_palette(self, value: str) -> None:
            palette = self.query_one("#command_palette", Static)
            if not value.startswith("/") or " " in value:
                palette.set_class(True, "hidden")
                palette.update("")
                return
            matches = [item for item in SLASH_COMMANDS if item.name.startswith(value)][:6]
            if not matches:
                palette.set_class(True, "hidden")
                palette.update("")
                return
            palette.set_class(False, "hidden")
            palette.update("\n".join(f"[bold #F2C96B]{item.name}[/]  [dim]{item.description}[/]" for item in matches))

        def _brand_text(self) -> str:
            version = self.runtime._project_version()
            provider = self.runtime._provider_label()
            model = self.runtime._model_label()
            width = max(30, self.size.width - 8)
            cwd = self.runtime._path_label(max(12, width // 3))
            return f"[bold #F2C96B]E V O L A[/]  v{version} · {provider}/{model} · {cwd}"

        def _drain_runtime_queue(self) -> None:
            self.runtime._drain_queue()
            self._sync_streaming_answer()
            if self.runtime.tool_logs:
                tools = self.query_one("#tools", EvolvaLog)
                for tool_log in self.runtime.tool_logs[self._rendered_tool_logs :]:
                    tools.write(tool_log)
                self._rendered_tool_logs = len(self.runtime.tool_logs)
            self._flush_runtime_messages()
            self._refresh_status()

        def _sync_streaming_answer(self) -> None:
            widget = self.query_one("#streaming_answer", Static)
            text = self.runtime._visible_stream_text()
            if text:
                widget.set_class(False, "hidden")
                safe = text.replace("[", "\\[")
                widget.update("[bold #D9B762]Evolva[/]\n" + safe + "[#F2C96B]▌[/]")
            else:
                widget.set_class(True, "hidden")
                widget.update("")

        def _flush_runtime_messages(self) -> None:
            for msg in self.runtime.messages[self._printed_messages :]:
                if msg.role == "You":
                    continue
                if msg.role == "Agent":
                    self._write_chat(f"[bold #D9B762]Evolva[/]\n{msg.text}")
                elif msg.role == "Error":
                    self._write_chat(f"[bold red]Error[/]\n{msg.text}")
                else:
                    self._write_chat(f"[dim]System[/]\n{msg.text}")
            self._printed_messages = len(self.runtime.messages)

        def _write_chat(self, text: str) -> None:
            self.query_one("#chat", EvolvaLog).write(text)

        def _thinking_line(self) -> str:
            """Return the animated reasoning indicator shown while Evolva is busy."""

            if self._thinking_started_at is None:
                self._thinking_started_at = time.monotonic()
            self._spinner_tick += 1
            frame = self.THINKING_FRAMES[(self._spinner_tick - 1) % len(self.THINKING_FRAMES)]
            elapsed = max(0, int(time.monotonic() - self._thinking_started_at))
            state = self.runtime.status if self.runtime.status and self.runtime.status not in {"Ready", "ready", ""} else "thinking"
            return f"[#F2C96B]{frame}[/] [bold #F2C96B]Orbiting…[/] [#A7A096]({elapsed}s · {state})[/]"

        def _refresh_status(self) -> None:
            thinking = self.query_one("#thinking", Static)
            approval = self.query_one("#approval", Static)
            if self.runtime.confirmation_prompt:
                approval.set_class(False, "hidden")
                approval.update("[bold #F2C96B]Approval required[/]\n" + self.runtime.confirmation_prompt)
            else:
                approval.set_class(True, "hidden")
                approval.update("")
            if self.runtime.busy:
                thinking.set_class(False, "hidden")
                thinking.update(self._thinking_line())
                state = "REASONING"
            else:
                thinking.set_class(True, "hidden")
                thinking.update("")
                self._spinner_tick = 0
                self._thinking_started_at = None
                state = "READY"
            if self.runtime.status and self.runtime.status not in {"Ready", "ready", "thinking", ""}:
                state = self.runtime.status
            status = self.runtime._render_status(
                str(state),
                max(20, self.size.width - 4),
                show_tools=self._compact_tool_view if self._compact_layout else self.show_tools,
            )
            self.query_one("#status", Static).update(status)

else:

    EvolvaInput = None  # type: ignore[misc,assignment]

    class EvolvaTextualApp:  # type: ignore[no-redef]  # pragma: no cover - fallback placeholder.
        """Placeholder used when Textual is not installed."""

        def __init__(self, *_args: Any, **_kwargs: Any):
            raise RuntimeError("Textual is not installed")


def run_tui(assume_yes: bool = False, show_tools: bool = True, config: AgentConfig | None = None) -> int:
    """Run Evolva's default Textual workbench, falling back to inline mode if unavailable."""

    return run_textual_tui(assume_yes=assume_yes, show_tools=show_tools, config=config)


def run_textual_tui(assume_yes: bool = False, show_tools: bool = True, config: AgentConfig | None = None) -> int:
    """Run the Textual-powered Evolva workbench.

    Textual gives Evolva a real app layout: persistent chat, tool stream,
    status/header/footer regions, key bindings, and live refresh. If the
    optional dependency is missing, Evolva keeps working via the inline TUI.
    """

    if not TEXTUAL_AVAILABLE:
        print("Textual is not installed; falling back to the inline TUI. Install with `pip install -e .`.")
        return EvolvaInlineTUI(assume_yes=assume_yes, show_tools=show_tools, config=config).run()
    app = EvolvaTextualApp(assume_yes=assume_yes, show_tools=show_tools, config=config)
    app.run()
    return 0


def run_fullscreen_tui(assume_yes: bool = False, show_tools: bool = True, config: AgentConfig | None = None) -> int:
    """Run the legacy curses renderer for users that explicitly want a full-screen TUI."""

    return EvolvaTUI(assume_yes=assume_yes, show_tools=show_tools, config=config).run()


class EvolvaInlineTUI:
    """Non-fullscreen terminal workbench inspired by modern Ink-style CLIs.

    The renderer keeps Evolva inside the normal terminal scrollback instead of
    clearing the whole screen. It reuses the same command and agent runtime as
    the curses TUI, but prints compact header/message/input blocks inline.
    """

    def __init__(self, assume_yes: bool = False, show_tools: bool = True, config: AgentConfig | None = None):
        self.app = EvolvaTUI(assume_yes=assume_yes, show_tools=show_tools, config=config)
        self.show_tools = show_tools
        self._printed_messages = 0
        self._interrupt_armed = False

    def run(self) -> int:
        self._print_header()
        if not self.app.agent.llm.available:
            print(self._dim("local mode · use /config wizard or F4 in fullscreen mode to connect a model"))
        while True:
            try:
                line = input(self._primary("› ")).strip()
            except EOFError:
                print()
                return 0
            except KeyboardInterrupt:
                if self._interrupt_armed:
                    print(f"\n{self._dim('bye · Evolva session closed')}")
                    return 0
                self._interrupt_armed = True
                print(f"\n{self._dim('Press Ctrl+C again to exit, or type /exit.')}")
                continue
            if not line:
                continue
            self._interrupt_armed = False
            if line in {"/exit", "/quit"}:
                return 0
            if line == "/config wizard":
                self._config_wizard()
                continue
            if line.startswith("/"):
                self.app._handle_command(line)
                self._wait_for_background()
                self._flush_messages()
                continue
            print(self._user(line))
            self.app.busy = True
            self.app.status = "thinking"
            try:
                result = self.app.agent.chat(line, event_callback=self._print_agent_event)
            except Exception as exc:
                print(self._error(f"Agent error: {exc}"))
                self.app.busy = False
                continue
            self.app.busy = False
            if self.show_tools and result.tool_logs:
                for log in result.tool_logs:
                    print(self._tool(log))
            print(self._agent(result.answer))

    def _print_agent_event(self, event: dict[str, Any]) -> None:
        rendered = self.app._format_agent_event(event)
        if rendered:
            print(self._tool(rendered))

    def _print_header(self) -> None:
        version = self.app._project_version()
        provider = self.app._provider_label()
        model = self.app._model_label()
        subtitle = f"{provider}_{model}" if provider != "local rule-mode" else "local_rule-mode"
        cwd = self.app._path_label(96)
        icon = ["╭───────●", "│  ╭───●", "│  ╰───●", "●──╮", "│  ╰───●", "╰───────●"]
        width = self._workbench_width()
        inner = width - 4
        rows = [
            f"{icon[0]:<14} E V O L A  Agent Workbench  v{version}",
            f"{icon[1]:<14} {subtitle}",
            f"{icon[2]:<14} {cwd}",
            f"{icon[3]:<14} Trace · Eval · Dream · Loop · MCP · Memory · Guardrails",
            f"{icon[4]:<14} /model  /mcp  /trace context latest  /loop run dream-loop",
            f"{icon[5]:<14} F2 model · F4 config · Ctrl+R trace · Ctrl+X context",
        ]
        print()
        print(self._primary("╭─ Evolva TUI Workbench " + "─" * max(0, width - 25) + "╮"))
        for row in rows:
            print(self._primary("│ ") + self._fit(row, inner) + self._primary(" │"))
        print(self._primary("╰" + "─" * (width - 2) + "╯"))

    def _flush_messages(self) -> None:
        for msg in self.app.messages[self._printed_messages :]:
            if msg.role == "You":
                print(self._user(msg.text))
            elif msg.role == "Agent":
                print(self._agent(msg.text))
            elif msg.role == "Error":
                print(self._error(msg.text))
            else:
                print(self._system(msg.text))
        self._printed_messages = len(self.app.messages)

    def _wait_for_background(self) -> None:
        while self.app.busy:
            self.app._drain_queue()
            time.sleep(0.05)
        self.app._drain_queue()

    def _config_wizard(self) -> None:
        print(self._system("Provider setup wizard. Values are saved to local git-ignored runtime config."))
        values: dict[str, Any] = {}
        model = input(f"model [{self.app.agent.config.model}]: ").strip()
        base_url = input(f"base_url [{self.app.agent.config.base_url}]: ").strip()
        temperature = input(f"temperature [{self.app.agent.config.temperature}]: ").strip()
        api_key = input("api_key [keep current]: ").strip()
        if model:
            values["model"] = model
        if base_url:
            values["base_url"] = base_url
        if temperature:
            values["temperature"] = float(temperature)
        if api_key:
            values["api_key"] = api_key
        if not values:
            print(self._dim("No changes."))
            return
        save_runtime_config(values, self.app.agent.config.runtime_config_file)
        self.app.agent.update_llm_config(**values)
        print(self._system(f"Provider config saved. model={self.app.agent.config.model}, api_key={mask_secret(self.app.agent.config.api_key)}"))

    def _terminal_width(self) -> int:
        try:
            return os.get_terminal_size().columns
        except OSError:
            return 96

    def _workbench_width(self) -> int:
        """Return a stable content width for the inline workbench."""
        return min(118, max(72, self._terminal_width() - 2))

    def _fit(self, text: str, width: int) -> str:
        if len(text) > width:
            text = text[: max(0, width - 1)] + "…"
        return text.ljust(width)

    def _wrap_text(self, text: str, width: int) -> list[str]:
        lines: list[str] = []
        for raw in text.splitlines() or [""]:
            if not raw:
                lines.append("")
                continue
            lines.extend(textwrap.wrap(raw, width=width, replace_whitespace=False, drop_whitespace=False) or [raw[:width]])
        return lines

    def _panel(self, title: str, text: str, *, accent: bool = True) -> str:
        width = self._workbench_width()
        inner = width - 4
        paint = self._primary if accent else self._dim
        label = f" {title} "
        lines = [paint("╭─" + label + "─" * max(0, width - len(label) - 3) + "╮")]
        for part in self._wrap_text(text, inner):
            lines.append(paint("│ ") + self._fit(part, inner) + paint(" │"))
        lines.append(paint("╰" + "─" * (width - 2) + "╯"))
        return "\n".join(lines)

    def _ansi(self, code: str, text: str) -> str:
        if not sys.stdout.isatty() or os.getenv("NO_COLOR"):
            return text
        return f"\033[{code}m{text}\033[0m"

    def _primary(self, text: str) -> str:
        return self._ansi("38;5;220;1", text)

    def _dim(self, text: str) -> str:
        return self._ansi("90", text)

    def _user(self, text: str) -> str:
        return f"{self._ansi('97;1', 'You ›')} {text}"

    def _agent(self, text: str) -> str:
        return self._panel("Evolva", text, accent=True)

    def _system(self, text: str) -> str:
        return self._panel("System", text, accent=False)

    def _tool(self, text: str) -> str:
        return self._panel("Trace / Tool Stream", text, accent=False)

    def _error(self, text: str) -> str:
        return self._panel("Error", text, accent=False)
