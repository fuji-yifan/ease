from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from evolva.connectors.base import Capability, RunRequest
from evolva.connectors.http_json import JsonHttpTarget
from evolva.connectors.http_json import _first_path
from evolva.connectors.http_openai import TargetRequestError
from evolva.connectors.process_http import ProcessHttpTarget
from evolva.eval.harness import EvalHarness
from evolva.project.manifest import ProjectSpec, TargetSpec
from evolva.project.verifier import PromptOverlayTarget, verify_candidate

SSE_BODY = (
    'event: session\ndata: {"sessionId": "sess-sse"}\n\n'
    'event: delta\ndata: {"content": "Hello "}\n\n'
    'event: delta\ndata: {"content": "world"}\n\n'
    'event: tool_start\ndata: {"callId": "c1", "tool": "search", "args": {"q": "x"}}\n\n'
    'event: tool_result\ndata: {"callId": "c1", "tool": "search", "ok": true, "summary": "1 result"}\n\n'
    'event: message\ndata: {"role": "assistant", "content": "Hello world!"}\n\n'
    'event: done\ndata: {"usage": {"inputTokens": 5, "outputTokens": 3}}\n\n'
)


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/sse":
            data = SSE_BODY.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/unauthorized":
            data = json.dumps({"message": "请先登录"}, ensure_ascii=False).encode()
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/headers":
            payload = {"answer": self.headers.get("X-Token", "")}
        elif self.path == "/inspect":
            payload = {"answer": json.dumps(body, ensure_ascii=False)}
        elif self.path == "/task":
            payload = {"answer": f"{body.get('scenario', '')}:{body.get('message', '')}"}
        else:
            payload = {
                "data": {
                    "answer": f"echo:{body.get('sessionId', '')}:{body.get('message', '')}",
                    "sessionId": "sess-1",
                    "tool_calls": [{"name": "demo", "arguments": {"step": 1}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2},
                }
            }
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        return


@pytest.fixture
def base_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


def _request(prompt: str = "hi") -> RunRequest:
    return RunRequest(task_id="t1", messages=[{"role": "user", "content": prompt}])


def test_json_request_template_and_response_paths(base_url):
    target = JsonHttpTarget(
        base_url,
        spec={
            "path": "/chat",
            "request": {"sessionId": "${session_id}", "scenario": "form", "message": "${prompt}"},
            "response": {
                "answer": "$.data.answer",
                "session_id": "$.data.sessionId",
                "tool_calls": "$.data.tool_calls",
                "usage": "$.data.usage",
            },
        },
    )
    trajectory = target.run(_request("hi"))

    assert trajectory.answer == "echo::hi"
    assert target._session_id == "sess-1"
    assert trajectory.tool_calls == [{"name": "demo", "arguments": {"step": 1}}]
    assert trajectory.usage == {"prompt_tokens": 3, "completion_tokens": 2}


def test_session_reuse_mode_injects_captured_id(base_url):
    spec = {
        "path": "/chat",
        "request": {"sessionId": "${session_id}", "message": "${prompt}"},
        "response": {"answer": "$.data.answer", "session_id": "$.data.sessionId"},
        "session": "reuse",
    }
    target = JsonHttpTarget(base_url, spec=spec)

    assert target.run(_request("one")).answer == "echo::one"
    assert target.run(_request("two")).answer == "echo:sess-1:two"


def test_session_task_mode_scopes_reuse_to_one_task(base_url):
    spec = {
        "path": "/chat",
        "request": {"sessionId": "${session_id}", "message": "${prompt}"},
        "response": {"answer": "$.data.answer", "session_id": "$.data.sessionId"},
        "session": "task",
    }
    target = JsonHttpTarget(base_url, spec=spec)

    def run(task_id: str, prompt: str) -> str:
        return target.run(RunRequest(task_id=task_id, messages=[{"role": "user", "content": prompt}])).answer

    assert run("t1", "one") == "echo::one"
    assert run("t1", "two") == "echo:sess-1:two"
    # A different task must not inherit the previous conversation.
    assert run("t2", "three") == "echo::three"
    assert run("t2", "four") == "echo:sess-1:four"


def test_request_template_can_use_task_fields(base_url):
    target = JsonHttpTarget(
        base_url,
        spec={
            "path": "/task",
            "request": {"scenario": "${task.scenario}", "message": "${prompt}"},
            "response": {"answer": "answer"},
        },
    )
    request = RunRequest(
        task_id="t1",
        messages=[{"role": "user", "content": "hi"}],
        metadata={"task": {"scenario": "data-analysis"}},
    )
    assert target.run(request).answer == "data-analysis:hi"

    no_scenario = RunRequest(task_id="t2", messages=[{"role": "user", "content": "hi"}])
    assert target.run(no_scenario).answer == ":hi"


def test_scenario_aliases_rewrite_task_scenario(base_url):
    target = JsonHttpTarget(
        base_url,
        spec={
            "path": "/task",
            "request": {"scenario": "${task.scenario}", "message": "${prompt}"},
            "response": {"answer": "answer"},
        },
        scenario_aliases={"submission": "data-analysis"},
    )
    request = RunRequest(
        task_id="t1",
        messages=[{"role": "user", "content": "hi"}],
        metadata={"task": {"scenario": "submission"}},
    )

    assert target.run(request).answer == "data-analysis:hi"
    untouched = RunRequest(
        task_id="t2",
        messages=[{"role": "user", "content": "hi"}],
        metadata={"task": {"scenario": "workflow-node"}},
    )
    assert target.run(untouched).answer == "workflow-node:hi"


def test_manifest_passes_scenario_aliases_to_targets(tmp_path: Path, base_url):
    manifest = tmp_path / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                "id: custom",
                f"root: {tmp_path}",
                "scenario_aliases:",
                "  submission: data-analysis",
                "targets:",
                "  external:",
                "    type: http_json",
                f"    base_url: {base_url}",
                "    path: /task",
                "    request: {scenario: '${task.scenario}', message: '${prompt}'}",
                "    response: {answer: answer}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    spec = ProjectSpec.from_file(manifest)
    assert spec.scenario_aliases == {"submission": "data-analysis"}

    request = RunRequest(
        task_id="t1",
        messages=[{"role": "user", "content": "hi"}],
        metadata={"task": {"scenario": "submission"}},
    )
    assert spec.build_target("external").run(request).answer == "data-analysis:hi"


def test_headers_expand_environment(base_url, monkeypatch):
    monkeypatch.setenv("AGENT_TOKEN", "secret-token")
    target = JsonHttpTarget(
        base_url,
        spec={"path": "/headers", "headers": {"X-Token": "${AGENT_TOKEN}"}, "response": {"answer": "answer"}},
    )

    assert target.run(_request()).answer == "secret-token"


def test_unauthorized_reply_carries_actionable_hint(base_url):
    target = JsonHttpTarget(
        base_url,
        spec={"path": "/unauthorized"},
        api_key_env="EASE_TEST_TOKEN",
        max_retries=0,
    )

    with pytest.raises(TargetRequestError) as info:
        target.run(_request())

    assert "HTTP 401" in str(info.value)
    assert "请先登录" in str(info.value)
    assert info.value.code == "TARGET_HTTP_401"
    assert "EASE_TEST_TOKEN" in info.value.hint


def test_sse_stream_collects_answer_tools_and_usage(base_url):
    target = JsonHttpTarget(
        base_url,
        spec={
            "path": "/sse",
            "request": {"message": "${prompt}"},
            "stream": {"format": "sse"},
        },
    )
    trajectory = target.run(_request())

    assert trajectory.answer == "Hello world!"
    assert trajectory.tool_calls == [
        {"name": "search", "arguments": {"q": "x"}, "ok": True, "summary": "1 result"}
    ]
    assert trajectory.usage == {"prompt_tokens": 5, "completion_tokens": 3}
    assert target._session_id == "sess-sse"


def test_invoked_tools_from_sse_tool_calls_feed_assertions(base_url, temp_config):
    target = JsonHttpTarget(
        base_url,
        spec={
            "path": "/sse",
            "request": {"message": "${prompt}"},
            "stream": {"format": "sse"},
        },
    )
    harness = EvalHarness(temp_config, target=target)

    passed = harness.run_task({"id": "p", "input": "hi", "expected_tools": ["search"]})
    failed = harness.run_task({"id": "f", "input": "hi", "expected_tools": ["form_create"]})
    forbidden = harness.run_task({"id": "n", "input": "hi", "forbidden_tools": ["search"]})

    assert passed.metrics["invoked_tools"] == ["search"]
    assert passed.metrics["invoked_tools_available"] is True
    assert passed.passed
    assert not failed.passed
    assert not forbidden.passed


def test_tool_sequence_assertion_works_for_external_target(base_url, temp_config):
    target = JsonHttpTarget(
        base_url,
        spec={
            "path": "/sse",
            "request": {"message": "${prompt}"},
            "stream": {"format": "sse"},
        },
    )
    harness = EvalHarness(temp_config, target=target)

    ok = harness.run_task({"id": "seq", "input": "hi", "expected_tool_sequence": ["search"]})
    bad = harness.run_task({"id": "seq-bad", "input": "hi", "expected_tool_sequence": ["search", "form_create"]})

    assert ok.passed
    assert not bad.passed


def test_tool_assertions_skip_when_json_response_has_no_tool_mapping(base_url, temp_config):
    target = JsonHttpTarget(
        base_url,
        spec={
            "path": "/task",
            "request": {"scenario": "${task.scenario}", "message": "${prompt}"},
            "response": {"answer": "answer"},
        },
    )
    harness = EvalHarness(temp_config, target=target)

    result = harness.run_task({"id": "skip", "input": "hi", "expected_tools": ["search"]})

    assert result.metrics["invoked_tools_available"] is False
    assert result.skipped
    assert "does not expose invoked tools" in result.skip_reason


def test_http_json_reports_real_prompt_chars(base_url, temp_config):
    target = JsonHttpTarget(
        base_url,
        spec={
            "path": "/task",
            "request": {"message": "${prompt}"},
            "response": {"answer": "answer"},
        },
    )
    harness = EvalHarness(temp_config, target=target)

    result = harness.run_task({"id": "chars", "input": "hi", "max_prompt_chars": 400})

    assert result.metrics["prompt_chars"] > 0
    assert result.passed


def test_first_path_supports_dotted_pointer_and_index():
    data = {"data": {"items": [{"answer": "ok"}], "a.b": 1}}

    assert _first_path(data, "$.data.items[0].answer") == "ok"
    assert _first_path(data, "/data/items/0/answer") == "ok"
    assert _first_path(data, "/data/a.b") == 1
    assert _first_path(data, "$.missing.path") is None


def _overlay_request() -> RunRequest:
    return RunRequest(
        task_id="t1",
        messages=[{"role": "user", "content": "hi"}],
        metadata={"ease_overlay": "OVERLAY"},
    )


def test_overlay_prepends_to_prompt_when_template_has_no_messages_slot(base_url):
    target = JsonHttpTarget(
        base_url,
        spec={"path": "/inspect", "request": {"message": "${prompt}"}, "response": {"answer": "answer"}},
    )

    payload = json.loads(target.run(_overlay_request()).answer)

    assert payload["message"] == "OVERLAY\n\nhi"


def test_overlay_placeholder_embeds_value_without_duplication(base_url):
    target = JsonHttpTarget(
        base_url,
        spec={
            "path": "/inspect",
            "request": {"constraints": "${overlay}", "message": "${prompt}"},
            "response": {"answer": "answer"},
        },
    )

    payload = json.loads(target.run(_overlay_request()).answer)

    assert payload["constraints"] == "OVERLAY"
    assert payload["message"] == "hi"


def test_overlay_flows_through_messages_placeholder(base_url):
    inner = JsonHttpTarget(
        base_url,
        spec={
            "path": "/inspect",
            "request": {"messages": "${messages}", "message": "${prompt}"},
            "response": {"answer": "answer"},
        },
    )

    payload = json.loads(PromptOverlayTarget(inner, "OVERLAY").run(_request()).answer)

    assert payload["messages"][0] == {"role": "system", "content": "OVERLAY"}
    assert payload["message"] == "hi"


def test_overlay_without_injectable_slot_raises(base_url):
    target = JsonHttpTarget(
        base_url,
        spec={"path": "/inspect", "request": {"message": "fixed"}, "response": {"answer": "answer"}},
    )

    with pytest.raises(TargetRequestError, match="shadow overlay cannot be injected"):
        target.run(_overlay_request())


def test_verify_candidate_shadows_http_json_targets(tmp_path: Path, base_url):
    spec = ProjectSpec(
        id="live-demo",
        name="Live Demo",
        root=tmp_path,
        targets={
            "live": TargetSpec(
                name="live",
                type="http_json",
                config={
                    "base_url": base_url,
                    "path": "/chat",
                    "request": {"message": "${prompt}"},
                    "response": {"answer": "answer"},
                },
            )
        },
    )
    report = {"tasks": {"t1": {"passed": False, "score": 0.0, "skipped": False}}}
    candidate = {
        "id": "cand_live",
        "guidance": "- always include the marker OVERLAY",
        "files": [],
        "evidence": [{"task": "t1"}],
    }

    result = verify_candidate(
        candidate,
        report,
        spec,
        [{"id": "t1", "input": "hi", "expected_contains": ["OVERLAY"]}],
        target_name="live",
    )

    # No holdout tasks in a one-task set: the improvement is reported as weak.
    assert result["status"] == "weak", result
    assert result["ok"] is False
    assert result["holdout_missing"] is True
    assert result["before_avg"] == 0.0
    assert result["after_avg"] == 1.0
    assert result["tasks"][0]["after_passed"] is True


def test_verify_candidate_rejects_http_json_without_injectable_slot(tmp_path: Path, base_url):
    spec = ProjectSpec(
        id="live-demo",
        name="Live Demo",
        root=tmp_path,
        targets={
            "live": TargetSpec(
                name="live",
                type="http_json",
                config={"base_url": base_url, "path": "/chat", "request": {"message": "fixed"}},
            )
        },
    )
    report = {"tasks": {"t1": {"passed": False, "score": 0.0, "skipped": False}}}
    candidate = {"id": "cand_live", "guidance": "- do better", "files": [], "evidence": [{"task": "t1"}]}

    result = verify_candidate(candidate, report, spec, [{"id": "t1", "input": "hi"}], target_name="live")

    assert result["status"] == "unsupported"
    assert "shadow rerun cannot inject guidance" in result["detail"]


def test_manifest_builds_http_json_and_managed_json_targets(tmp_path: Path, base_url):
    manifest = tmp_path / "project.yaml"
    manifest.write_text(
        "\n".join(
            [
                "id: custom",
                f"root: {tmp_path}",
                "targets:",
                "  external:",
                "    type: http_json",
                f"    base_url: {base_url}",
                "    path: /chat",
                "    request: {message: '${prompt}'}",
                "    response: {answer: '$.data.answer'}",
                "  managed:",
                "    type: process_http",
                "    command: ['node', 'server.js']",
                "    port: 3002",
                "    base_path: /api/v1",
                "    protocol: http_json",
                f"    base_url: {base_url}",
                "    path: /chat",
                "    stream: {format: sse}",
            ]
        ),
        encoding="utf-8",
    )
    spec = ProjectSpec.from_file(manifest)

    external = spec.build_target("external")
    assert isinstance(external, JsonHttpTarget)
    assert external.run(_request()).answer == "echo::hi"

    managed = spec.build_target("managed")
    assert isinstance(managed, ProcessHttpTarget)
    assert managed.capabilities().protocol == "http_json"
    assert Capability.STREAM in managed.capabilities().caps
    assert isinstance(managed._client, JsonHttpTarget)
    assert managed._client.base_url.endswith("/api/v1")
