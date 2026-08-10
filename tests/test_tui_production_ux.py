from __future__ import annotations

import asyncio
import threading
import time

import pytest

import evolva.tui as tui_module
from evolva.agent.core import EvolvaAgent, TurnResult
from evolva.agent.llm import CancellationToken, LLMError, LLMResponse
from evolva.tui import EvolvaTUI, PermissionMode, TUIConfirmation, TUIFailure


def test_permission_mode_decision_table(temp_config) -> None:
    app = EvolvaTUI(config=temp_config)
    confirmer = TUIConfirmation(app)

    app.agent.session_approvals.add("stale-shell-approval")
    app.set_permission_mode(PermissionMode.PLAN)
    assert not app.agent.session_approvals
    assert confirmer.ask_request({"tool": "write_file", "capabilities": ["write_file"]}) == "deny"

    app.set_permission_mode(PermissionMode.ACCEPT_EDITS)
    assert confirmer.ask_request({"tool": "write_file", "capabilities": ["read_file", "write_file"]}) == "automatic"

    app.set_permission_mode(PermissionMode.BYPASS)
    assert confirmer.ask_request({"tool": "shell", "capabilities": ["shell"]}) == "automatic"


@pytest.mark.skipif(not tui_module.TEXTUAL_AVAILABLE, reason="Textual is not installed")
def test_textual_approval_keys_resolve_waiting_worker(temp_config) -> None:
    async def run_case() -> None:
        app = tui_module.EvolvaTextualApp(config=temp_config)
        async with app.run_test(size=(100, 30)) as pilot:
            result: dict[str, str] = {}
            worker = threading.Thread(
                target=lambda: result.setdefault("answer", app.runtime.request_approval("Allow write?")),
                daemon=True,
            )
            worker.start()
            for _ in range(100):
                if app.runtime.confirmation_event is not None:
                    break
                await asyncio.sleep(0.01)
            assert app.runtime.confirmation_event is not None
            app._refresh_status()
            approval = app.query_one("#approval", tui_module.Static)
            assert "Allow write?" in str(getattr(approval, "_Static__content", ""))
            await pilot.press("y")
            worker.join(timeout=1)
            assert result == {"answer": "once"}
            assert app.runtime.confirmation_event is None

    asyncio.run(run_case())


@pytest.mark.skipif(not tui_module.TEXTUAL_AVAILABLE, reason="Textual is not installed")
def test_textual_permission_mode_is_visible_and_cycleable(temp_config) -> None:
    async def run_case() -> None:
        app = tui_module.EvolvaTextualApp(assume_yes=True, config=temp_config)
        async with app.run_test(size=(100, 30)) as pilot:
            app._refresh_status()
            status = str(getattr(app.query_one("#status", tui_module.Static), "_Static__content", ""))
            assert "perm:bypass" in status
            await pilot.press("shift+tab")
            assert app.runtime.permission_mode is PermissionMode.ASK
            app._refresh_status()
            status = str(getattr(app.query_one("#status", tui_module.Static), "_Static__content", ""))
            assert "perm:ask" in status

    asyncio.run(run_case())


def test_approval_can_be_resolved_without_textual(temp_config) -> None:
    app = EvolvaTUI(config=temp_config)
    result: dict[str, str] = {}
    worker = threading.Thread(target=lambda: result.setdefault("answer", app.request_approval("approve")), daemon=True)
    worker.start()
    for _ in range(100):
        if app.confirmation_event is not None:
            break
        time.sleep(0.001)
    assert app.resolve_approval("session") is True
    worker.join(timeout=1)
    assert result == {"answer": "session"}
    assert app.resolve_approval("once") is False


def test_tui_failure_and_retry_keep_actionable_prompt(temp_config, monkeypatch) -> None:
    failure = TUIFailure.from_exception(
        LLMError(
            "LLM HTTP 403: forbidden",
            kind="authentication",
            status_code=403,
            request_id="req-1",
            attempts=1,
            action="Open config and verify credentials.",
        ),
        prompt="finish the refactor",
    )
    assert "AUTHENTICATION" in failure.render()
    assert "req-1" in failure.render()
    assert "/retry" in failure.render()

    app = EvolvaTUI(config=temp_config)
    app.queue.put(("error", failure))
    app._drain_queue()
    assert app.last_failed_input == "finish the refactor"
    launched = []
    monkeypatch.setattr(app, "_launch_chat", launched.append)
    app._handle_command("/retry")
    assert launched == ["finish the refactor"]
    assert app.busy is True


def test_tui_provider_doctor_reports_resolved_protocol(temp_config, monkeypatch) -> None:
    cfg = temp_config.__class__(
        **{
            **temp_config.__dict__,
            "api_key": "sk-test",
            "base_url": "https://llm.example/v1/responses",
            "llm_api_mode": "auto",
        }
    )
    app = EvolvaTUI(config=cfg)
    monkeypatch.setattr(
        app.agent.llm,
        "probe",
        lambda **_kwargs: {
            **app.agent.llm.diagnostics(),
            "ok": True,
            "latency_ms": 12,
            "request_id": "req-doctor",
            "response_model": "gpt-test",
        },
    )
    app._handle_command("/doctor")
    message = app.messages[-1].text
    assert "mode: responses" in message
    assert "https://llm.example/v1/responses" in message
    assert "configured" in message
    for _ in range(100):
        app._drain_queue()
        if not app.doctor_running:
            break
        time.sleep(0.001)
    assert "Provider preflight passed" in app.messages[-1].text
    assert "req-doctor" in app.messages[-1].text


def test_provider_doctor_failure_does_not_finish_active_agent_run(temp_config) -> None:
    app = EvolvaTUI(config=temp_config)
    app.busy = True
    app.doctor_running = True
    failure = TUIFailure("request", "LLM HTTP 404", "Check the endpoint.", status_code=404)
    app.queue.put(("doctor_error", failure))

    app._drain_queue()

    assert app.busy is True
    assert app.doctor_running is False
    assert "Provider preflight failed" in app.messages[-1].text
    assert "HTTP 404" in app.messages[-1].text


@pytest.mark.skipif(not tui_module.TEXTUAL_AVAILABLE, reason="Textual is not installed")
def test_textual_editor_supports_cursor_multiline_undo_and_history() -> None:
    class Key:
        def __init__(self, key: str, character: str | None = None):
            self.key = key
            self.character = character
            self.stopped = False
            self.prevented = False

        def stop(self) -> None:
            self.stopped = True

        def prevent_default(self) -> None:
            self.prevented = True

    editor = tui_module.EvolvaInput()
    editor.has_focus = True
    editor.update = lambda *_args, **_kwargs: None
    editor.set_value("abc")
    asyncio.run(editor._on_key(Key("left")))
    asyncio.run(editor._on_key(Key("x", "x")))
    assert editor.value == "abxc"
    assert editor.cursor_position == 3

    asyncio.run(editor._on_key(Key("ctrl+j")))
    asyncio.run(editor._on_key(Key("z", "z")))
    assert editor.value == "abx\nzc"
    asyncio.run(editor._on_key(Key("ctrl+z")))
    assert editor.value == "abx\nc"

    editor.push_history("first command")
    editor.push_history("second command")
    editor.set_value("draft")
    asyncio.run(editor._on_key(Key("up")))
    assert editor.value == "second command"
    asyncio.run(editor._on_key(Key("up")))
    assert editor.value == "first command"
    asyncio.run(editor._on_key(Key("down")))
    asyncio.run(editor._on_key(Key("down")))
    assert editor.value == "draft"


@pytest.mark.skipif(not tui_module.TEXTUAL_AVAILABLE, reason="Textual is not installed")
def test_textual_compact_layout_and_slash_menu(temp_config) -> None:
    async def run_case() -> None:
        app = tui_module.EvolvaTextualApp(show_tools=True, config=temp_config)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            brand = app.query_one("#brand", tui_module.Static)
            chat = app.query_one("#chat", tui_module.EvolvaLog)
            chat_panel = app.query_one("#chat_panel")
            tools = app.query_one("#tool_panel")
            assert brand.size.height <= 3
            assert chat.size.height >= 8
            assert tools.size.width == 0

            app.action_toggle_tools()
            await pilot.pause()
            assert chat_panel.size.width == 0
            assert tools.size.width > 0
            app.action_toggle_tools()
            await pilot.pause()
            assert chat_panel.size.width > 0
            assert tools.size.width == 0

            editor = app.query_one("#input", tui_module.EvolvaInput)
            editor.set_value("/he")
            await pilot.pause()
            palette = app.query_one("#command_palette", tui_module.Static)
            assert "hidden" not in palette.classes
            assert "/help" in str(getattr(palette, "_Static__content", ""))
            await pilot.press("tab")
            assert editor.value == "/help"

    asyncio.run(run_case())


def test_runtime_starts_queued_prompt_after_result_or_error(temp_config, monkeypatch) -> None:
    app = EvolvaTUI(config=temp_config)
    launched: list[str] = []
    monkeypatch.setattr(app, "_launch_chat", launched.append)
    app.busy = True
    assert app.enqueue_input("second request") == 1
    app.queue.put(("agent_result", TurnResult("first done")))
    app._drain_queue()
    assert launched == ["second request"]
    assert app.busy is True
    assert not app.pending_inputs

    app.enqueue_input("third request")
    app.queue.put(("error", TUIFailure("network", "offline", "retry", prompt="second request", retryable=True)))
    app._drain_queue()
    assert launched == ["second request", "third request"]


@pytest.mark.skipif(not tui_module.TEXTUAL_AVAILABLE, reason="Textual is not installed")
def test_textual_busy_submit_is_queued_and_ctrl_c_cancels(temp_config) -> None:
    async def run_case() -> None:
        app = tui_module.EvolvaTextualApp(config=temp_config)
        async with app.run_test(size=(100, 30)):
            editor = app.query_one("#input", tui_module.EvolvaInput)
            app.runtime.busy = True
            token = CancellationToken()
            app.runtime.current_cancellation = token
            app.on_evolva_input_submitted(tui_module.EvolvaInput.Submitted(editor, "important follow-up"))
            assert list(app.runtime.pending_inputs) == ["important follow-up"]
            app.action_interrupt()
            assert token.cancelled

            app.runtime.busy = False
            app.runtime.current_cancellation = None
            editor.set_value("draft text")
            app.action_interrupt()
            assert editor.value == ""

    asyncio.run(run_case())


def test_agent_streams_runtime_deltas_before_final_result(temp_config) -> None:
    class StreamingLLM:
        available = True

        def chat_stream(self, messages, *, on_chunk=None, **kwargs):
            assert messages
            if on_chunk is not None:
                on_chunk("streamed ")
                on_chunk("answer")
            return LLMResponse("streamed answer", model="stream-model", finish_reason="stop")

    agent = EvolvaAgent(temp_config, assume_yes=True)
    agent.llm = StreamingLLM()
    events: list[dict] = []
    result = agent.chat("say hello", event_callback=events.append, stream_response=True)

    kinds = [event["kind"] for event in events]
    assert "llm_stream_start" in kinds
    assert kinds.count("llm_delta") == 2
    assert result.answer == "streamed answer"


def test_tui_stream_buffer_hides_json_actions_and_keeps_partial_answer(temp_config) -> None:
    app = EvolvaTUI(config=temp_config)
    app.queue.put(("agent_stream_reset", {"step": 1}))
    app.queue.put(("agent_delta", '{"tool":'))
    app._drain_queue()
    assert app._visible_stream_text() == ""

    app.queue.put(("agent_stream_reset", {"step": 2}))
    app.queue.put(("agent_delta", "Useful "))
    app.queue.put(("agent_delta", "answer"))
    app._drain_queue()
    assert app._visible_stream_text() == "Useful answer"
    assert EvolvaTUI._format_agent_event({"kind": "tool_call_start", "data": {"tool": "read_file"}}) == "RUN   read_file"


def test_tui_rewind_preview_and_apply(temp_config) -> None:
    app = EvolvaTUI(assume_yes=True, config=temp_config)
    target = temp_config.root / "rewind.txt"
    target.write_text("before", encoding="utf-8")
    app.agent.file_checkpoints.record_before("run-ui", target)
    target.write_text("after", encoding="utf-8")
    app.agent.file_checkpoints.record_after("run-ui", target)

    app._handle_command("/rewind show run-ui")
    assert "rewind.txt" in app.messages[-1].text
    app._handle_command("/rewind apply run-ui")
    for _ in range(100):
        app._drain_queue()
        if not app.busy:
            break
        time.sleep(0.01)

    assert target.read_text(encoding="utf-8") == "before"
    assert any("File rewind `run-ui`: ok" in message.text for message in app.messages)


def test_engineering_status_is_width_aware_and_actionable(temp_config) -> None:
    app = EvolvaTUI(config=temp_config)
    app.pending_inputs.append("queued")
    status = app._render_status("READY", 160, show_tools=True)
    assert "perm:ask" in status
    assert "git:no-git" in status
    assert "s:" in status
    assert "m:rule-mode" in status
    assert "ctx:" in status
    assert "q:1" in status
    assert "tools:on" in status

    compact = app._render_status("READY", 60, show_tools=False)
    assert len(compact) <= 60
    assert compact.startswith("READY")


def test_git_status_refresh_does_not_block_rendering(temp_config, monkeypatch) -> None:
    app = EvolvaTUI(config=temp_config)

    class Result:
        returncode = 0
        stdout = "## feature/tui\n M evolva/tui.py\n"

    def slow_status(*_args, **_kwargs):
        time.sleep(0.1)
        return Result()

    monkeypatch.setattr(tui_module.subprocess, "run", slow_status)
    started = time.monotonic()
    initial = app._git_status()
    elapsed = time.monotonic() - started

    assert initial == ("no-git", False)
    assert elapsed < 0.05
    for _ in range(100):
        if not app._git_refreshing:
            break
        time.sleep(0.005)
    assert app._git_cache == ("feature/tui", True)
