from __future__ import annotations

import io
import json
import urllib.error

import pytest

from evolva.agent.images import image_part, is_image_url, user_content_with_images
from evolva.agent.llm import LLMError, OpenAICompatibleLLM, extract_json_object


def test_extract_json_object_plain_fenced_and_nested():
    assert extract_json_object('{"final":"ok"}') == {"final": "ok"}
    assert extract_json_object('```json\n{"tool":{"args":{"x":1}}}\n```') == {"tool": {"args": {"x": 1}}}
    assert extract_json_object('prefix {"text":"brace } inside"} suffix') == {"text": "brace } inside"}


def test_extract_json_object_returns_none_for_missing_or_invalid_json():
    assert extract_json_object("no json here") is None
    assert extract_json_object('{"broken":') is None


def test_llm_available_reflects_api_key(temp_config):
    assert not OpenAICompatibleLLM(temp_config).available
    assert OpenAICompatibleLLM(temp_config.__class__(**{**temp_config.__dict__, "api_key": "sk-test"})).available


def test_llm_chat_posts_openai_compatible_payload(monkeypatch, temp_config):
    cfg = temp_config.__class__(**{**temp_config.__dict__, "api_key": "sk-test", "base_url": "https://llm.example/v1", "model": "demo-model"})
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": "hello"}}]}).encode()

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["timeout"] = timeout
        captured["headers"] = dict(req.header_items())
        captured["payload"] = json.loads(req.data.decode())
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    resp = OpenAICompatibleLLM(cfg).chat([{"role": "user", "content": "hi"}], temperature=0.7)

    assert resp.content == "hello"
    assert captured["url"] == "https://llm.example/v1/chat/completions"
    assert captured["payload"]["model"] == "demo-model"
    assert captured["payload"]["temperature"] == 0.7
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    assert captured["timeout"] == cfg.request_timeout


def test_llm_normalizes_native_tool_calls(monkeypatch, temp_config):
    cfg = temp_config.__class__(**{**temp_config.__dict__, "api_key": "sk-test"})
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, *args):
            return json.dumps(
                {
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_read",
                                        "type": "function",
                                        "function": {"name": "read_file", "arguments": '{"path":"README.md"}'},
                                    }
                                ],
                            },
                        }
                    ]
                }
            ).encode()

    def fake_urlopen(req, timeout):
        captured["payload"] = json.loads(req.data.decode())
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    tools = [{"type": "function", "function": {"name": "read_file", "description": "read", "parameters": {"type": "object"}}}]

    response = OpenAICompatibleLLM(cfg).chat([{"role": "user", "content": "read"}], tools=tools, tool_choice="auto")

    assert response.content == ""
    assert response.tool_calls[0].id == "call_read"
    assert response.tool_calls[0].arguments == {"path": "README.md"}
    assert captured["payload"]["tools"] == tools
    assert captured["payload"]["tool_choice"] == "auto"


def test_llm_chat_accepts_per_request_timeout(monkeypatch, temp_config):
    cfg = temp_config.__class__(**{**temp_config.__dict__, "api_key": "sk-test"})
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": "hello"}}]}).encode()

    def fake_urlopen(req, timeout):
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    OpenAICompatibleLLM(cfg).chat([{"role": "user", "content": "hi"}], timeout=420)

    assert captured["timeout"] == 420


def test_llm_chat_accepts_per_request_model(monkeypatch, temp_config):
    cfg = temp_config.__class__(**{**temp_config.__dict__, "api_key": "sk-test", "model": "default-model"})
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": "hello"}}]}).encode()

    def fake_urlopen(req, timeout):
        captured["payload"] = json.loads(req.data.decode())
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    OpenAICompatibleLLM(cfg).chat([{"role": "user", "content": "hi"}], model="coding-model")

    assert captured["payload"]["model"] == "coding-model"


def test_llm_chat_uses_configured_default_temperature(monkeypatch, temp_config):
    cfg = temp_config.__class__(**{**temp_config.__dict__, "api_key": "sk-test", "temperature": 1.0})
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": "hello"}}]}).encode()

    def fake_urlopen(req, timeout):
        captured["payload"] = json.loads(req.data.decode())
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    OpenAICompatibleLLM(cfg).chat([{"role": "user", "content": "hi"}])

    assert captured["payload"]["temperature"] == 1.0


def test_llm_chat_retries_without_temperature_when_provider_requires_default(monkeypatch, temp_config):
    cfg = temp_config.__class__(**{**temp_config.__dict__, "api_key": "sk-test", "base_url": "https://llm.example/v1", "temperature": 0.2})
    payloads = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

    class FakeHTTPError(urllib.error.HTTPError):
        def read(self):
            return b'{"error":{"message":"Unsupported value: temperature only supports default"}}'

    def fake_urlopen(req, timeout):
        payloads.append(json.loads(req.data.decode()))
        if len(payloads) == 1:
            raise FakeHTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO())
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    resp = OpenAICompatibleLLM(cfg).chat([{"role": "user", "content": "hi"}], temperature=0.1)

    assert resp.content == "ok"
    assert payloads[0]["temperature"] == 0.1
    assert "temperature" not in payloads[1]


def test_llm_chat_retries_transient_http_errors(monkeypatch, temp_config):
    cfg = temp_config.__class__(**{**temp_config.__dict__, "api_key": "sk-test", "llm_max_retries": 2, "llm_retry_backoff": 0})
    calls = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": "ok after retry"}}]}).encode()

    class FakeHTTPError(urllib.error.HTTPError):
        def read(self):
            return b'{"error":"temporary"}'

    def fake_urlopen(req, timeout):
        calls.append(json.loads(req.data.decode()))
        if len(calls) == 1:
            raise FakeHTTPError(req.full_url, 500, "Server Error", {}, io.BytesIO())
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    resp = OpenAICompatibleLLM(cfg).chat([{"role": "user", "content": "hi"}])

    assert resp.content == "ok after retry"
    assert len(calls) == 2


def test_llm_chat_does_not_retry_non_transient_http_errors(monkeypatch, temp_config):
    cfg = temp_config.__class__(**{**temp_config.__dict__, "api_key": "sk-test", "llm_max_retries": 3, "llm_retry_backoff": 0})
    calls = []

    class FakeHTTPError(urllib.error.HTTPError):
        def read(self):
            return b'{"error":"bad auth"}'

    def fake_urlopen(req, timeout):
        calls.append(req.full_url)
        raise FakeHTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    with pytest.raises(RuntimeError, match="LLM HTTP 401"):
        OpenAICompatibleLLM(cfg).chat([{"role": "user", "content": "hi"}])

    assert len(calls) == 1


def test_llm_chat_json_validates_required_keys(monkeypatch, temp_config):
    cfg = temp_config.__class__(**{**temp_config.__dict__, "api_key": "sk-test"})

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": '```json\n{"final":"ok"}\n```'}}]}).encode()

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: FakeResponse())

    llm = OpenAICompatibleLLM(cfg)
    assert llm.chat_json([{"role": "user", "content": "hi"}], required_keys=["final"]) == {"final": "ok"}
    with pytest.raises(RuntimeError, match="missing required keys"):
        llm.chat_json([{"role": "user", "content": "hi"}], required_keys=["tool"])


def test_llm_chat_surfaces_http_error(monkeypatch, temp_config):
    cfg = temp_config.__class__(**{**temp_config.__dict__, "api_key": "sk-test"})

    class FakeHTTPError(urllib.error.HTTPError):
        def read(self):
            return b'{"error":"bad"}'

    def fake_urlopen(req, timeout):
        raise FakeHTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="LLM HTTP 401"):
        OpenAICompatibleLLM(cfg).chat([{"role": "user", "content": "hi"}])


def test_llm_responses_endpoint_payload_and_content(monkeypatch, temp_config):
    cfg = temp_config.__class__(
        **{
            **temp_config.__dict__,
            "api_key": "sk-test",
            "base_url": "https://llm.example/v1/responses",
            "llm_api_mode": "auto",
            "model": "response-model",
        }
    )
    captured = {}

    class FakeResponse:
        headers = {"x-request-id": "req-response"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, *args):
            return json.dumps(
                {
                    "id": "resp_1",
                    "model": "response-model",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "hello from responses"}],
                        }
                    ],
                    "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7},
                }
            ).encode()

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["payload"] = json.loads(req.data.decode())
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    response = OpenAICompatibleLLM(cfg).chat(
        [{"role": "system", "content": "be useful"}, {"role": "user", "content": "hi"}]
    )

    assert captured["url"] == "https://llm.example/v1/responses"
    assert captured["payload"]["instructions"] == "be useful"
    assert captured["payload"]["input"] == [{"role": "user", "content": "hi"}]
    assert "messages" not in captured["payload"]
    assert response.content == "hello from responses"
    assert response.request_id == "req-response"
    assert response.usage == {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}


def test_llm_probe_sends_bounded_request_and_reports_latency(monkeypatch, temp_config):
    cfg = temp_config.__class__(
        **{
            **temp_config.__dict__,
            "api_key": "sk-test",
            "base_url": "https://llm.example/v1/responses",
            "llm_api_mode": "responses",
            "model": "probe-model",
        }
    )
    captured = {}

    class FakeResponse:
        headers = {"x-request-id": "req-probe"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, *args):
            return json.dumps(
                {
                    "id": "resp_probe",
                    "model": "probe-model",
                    "status": "completed",
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}],
                }
            ).encode()

    def fake_urlopen(req, timeout):
        captured["payload"] = json.loads(req.data.decode())
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    report = OpenAICompatibleLLM(cfg).probe(timeout=7)

    assert captured["payload"]["max_output_tokens"] == 1
    assert captured["timeout"] == 7
    assert report["ok"] is True
    assert report["request_id"] == "req-probe"
    assert report["latency_ms"] >= 0


def test_llm_responses_normalizes_function_calls(monkeypatch, temp_config):
    cfg = temp_config.__class__(
        **{**temp_config.__dict__, "api_key": "sk-test", "base_url": "https://llm.example/v1", "llm_api_mode": "responses"}
    )
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, *args):
            return json.dumps(
                {
                    "id": "resp_tools",
                    "status": "completed",
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_1",
                            "call_id": "call_read",
                            "name": "read_file",
                            "arguments": '{"path":"README.md"}',
                        }
                    ],
                }
            ).encode()

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["payload"] = json.loads(req.data.decode())
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    tools = [{"type": "function", "function": {"name": "read_file", "description": "read", "parameters": {"type": "object"}}}]
    response = OpenAICompatibleLLM(cfg).chat([{"role": "user", "content": "read"}], tools=tools)

    assert captured["url"] == "https://llm.example/v1/responses"
    assert captured["payload"]["tools"] == [
        {"type": "function", "name": "read_file", "description": "read", "parameters": {"type": "object"}}
    ]
    assert response.tool_calls[0].id == "call_read"
    assert response.tool_calls[0].arguments == {"path": "README.md"}


def test_llm_error_is_classified_and_redacted(monkeypatch, temp_config):
    credential = "opaque-internal-credential"
    cfg = temp_config.__class__(**{**temp_config.__dict__, "api_key": credential, "llm_max_retries": 0})

    class FakeHTTPError(urllib.error.HTTPError):
        def read(self):
            return f'{{"error":"Credential {credential} is invalid"}}'.encode()

    def fake_urlopen(req, timeout):
        raise FakeHTTPError(req.full_url, 403, "Forbidden", {"x-request-id": "req-auth"}, io.BytesIO())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    with pytest.raises(LLMError) as caught:
        OpenAICompatibleLLM(cfg).chat([{"role": "user", "content": "hi"}])

    error = caught.value
    assert error.kind == "authentication"
    assert error.status_code == 403
    assert error.request_id == "req-auth"
    assert error.retryable is False
    assert credential not in str(error)
    assert "[REDACTED:api_key]" in str(error)
    assert "Open config" in error.action


def test_llm_chat_stream_emits_text_and_native_tool_calls(monkeypatch, temp_config):
    cfg = temp_config.__class__(**{**temp_config.__dict__, "api_key": "sk-test", "llm_api_mode": "chat"})
    captured = {}

    class FakeResponse:
        headers = {"x-request-id": "req-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __iter__(self):
            events = [
                {"model": "stream-model", "choices": [{"delta": {"content": "hel"}}]},
                {"choices": [{"delta": {"content": "lo"}}]},
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {"index": 0, "id": "call_1", "function": {"name": "read_", "arguments": '{"path"'}}
                                ]
                            }
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "delta": {"tool_calls": [{"index": 0, "function": {"name": "file", "arguments": ':"README.md"}'}}]},
                        }
                    ]
                },
                {"usage": {"total_tokens": 9}, "choices": []},
            ]
            return iter([f"data: {json.dumps(event)}\n\n".encode() for event in events] + [b"data: [DONE]\n\n"])

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["payload"] = json.loads(req.data.decode())
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    chunks: list[str] = []
    response = OpenAICompatibleLLM(cfg).chat_stream(
        [{"role": "user", "content": "hi"}],
        on_chunk=chunks.append,
        tools=[{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
    )

    assert captured["url"].endswith("/chat/completions")
    assert captured["payload"]["stream"] is True
    assert chunks == ["hel", "lo"]
    assert response.content == "hello"
    assert response.tool_calls[0].name == "read_file"
    assert response.tool_calls[0].arguments == {"path": "README.md"}
    assert response.usage == {"total_tokens": 9}


def test_llm_chat_stream_retries_transient_failure_before_output(monkeypatch, temp_config):
    cfg = temp_config.__class__(
        **{**temp_config.__dict__, "api_key": "sk-test", "llm_max_retries": 1, "llm_retry_backoff": 0}
    )
    calls = 0

    class FakeHTTPError(urllib.error.HTTPError):
        def read(self):
            return b'{"error":"temporary"}'

    class FakeResponse:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __iter__(self):
            event = {"choices": [{"finish_reason": "stop", "delta": {"content": "ok"}}]}
            return iter([f"data: {json.dumps(event)}\n\n".encode(), b"data: [DONE]\n\n"])

    def fake_urlopen(req, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise FakeHTTPError(req.full_url, 500, "Server Error", {}, io.BytesIO())
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    response = OpenAICompatibleLLM(cfg).chat_stream([{"role": "user", "content": "hi"}])

    assert calls == 2
    assert response.content == "ok"
    assert response.attempts == 2


def test_llm_chat_stream_retries_without_unsupported_temperature(monkeypatch, temp_config):
    cfg = temp_config.__class__(
        **{**temp_config.__dict__, "api_key": "sk-test", "temperature": 0.2, "llm_max_retries": 0}
    )
    payloads = []

    class FakeHTTPError(urllib.error.HTTPError):
        def read(self):
            return b'{"error":"temperature unsupported; use default"}'

    class FakeResponse:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __iter__(self):
            event = {"choices": [{"finish_reason": "stop", "delta": {"content": "ok"}}]}
            return iter([f"data: {json.dumps(event)}\n\n".encode(), b"data: [DONE]\n\n"])

    def fake_urlopen(req, timeout):
        payloads.append(json.loads(req.data.decode()))
        if len(payloads) == 1:
            raise FakeHTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO())
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    response = OpenAICompatibleLLM(cfg).chat_stream([{"role": "user", "content": "hi"}])

    assert payloads[0]["temperature"] == 0.2
    assert "temperature" not in payloads[1]
    assert response.content == "ok"
    assert response.attempts == 2


def test_llm_chat_stream_does_not_replay_after_partial_output(monkeypatch, temp_config):
    cfg = temp_config.__class__(
        **{**temp_config.__dict__, "api_key": "sk-test", "llm_max_retries": 2, "llm_retry_backoff": 0}
    )
    calls = 0
    chunks: list[str] = []

    class FakeResponse:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __iter__(self):
            event = {"choices": [{"delta": {"content": "partial"}}]}
            yield f"data: {json.dumps(event)}\n\n".encode()
            raise urllib.error.URLError("connection reset")

    def fake_urlopen(req, timeout):
        nonlocal calls
        calls += 1
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    with pytest.raises(LLMError, match="streaming request failed"):
        OpenAICompatibleLLM(cfg).chat_stream(
            [{"role": "user", "content": "hi"}],
            on_chunk=chunks.append,
        )

    assert calls == 1
    assert chunks == ["partial"]


def test_llm_responses_stream_emits_output_deltas(monkeypatch, temp_config):
    cfg = temp_config.__class__(
        **{**temp_config.__dict__, "api_key": "sk-test", "base_url": "https://llm.example/v1/responses", "llm_api_mode": "auto"}
    )
    captured = {}

    class FakeResponse:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __iter__(self):
            events = [
                {"type": "response.output_text.delta", "delta": "first "},
                {"type": "response.output_text.delta", "delta": "answer"},
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_stream",
                        "model": "response-model",
                        "status": "completed",
                        "output": [],
                        "usage": {"total_tokens": 5},
                    },
                },
            ]
            return iter([f"data: {json.dumps(event)}\n\n".encode() for event in events])

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["payload"] = json.loads(req.data.decode())
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    chunks: list[str] = []
    response = OpenAICompatibleLLM(cfg).chat_stream([{"role": "user", "content": "hi"}], on_chunk=chunks.append)

    assert captured["url"] == "https://llm.example/v1/responses"
    assert captured["payload"]["stream"] is True
    assert "messages" not in captured["payload"]
    assert chunks == ["first ", "answer"]
    assert response.content == "first answer"
    assert response.request_id == "resp_stream"


def test_image_url_and_local_image_parts(tmp_path):
    assert is_image_url("https://example.com/a.png")
    assert not is_image_url("/tmp/a.png")

    image = tmp_path / "tiny.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    part = image_part("tiny.png", root=tmp_path)
    assert part["type"] == "image_url"
    assert part["image_url"]["url"].startswith("data:image/png;base64,")

    content = user_content_with_images("describe", ["https://example.com/a.webp", "tiny.png"], root=tmp_path)
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "describe"}
    assert len(content) == 3


def test_image_part_rejects_missing_escape_and_unsupported(tmp_path):
    outside = tmp_path.parent / "outside.png"
    outside.write_bytes(b"x")
    with pytest.raises(ValueError, match="escapes"):
        image_part(str(outside), root=tmp_path)
    with pytest.raises(FileNotFoundError):
        image_part("missing.png", root=tmp_path)
    text_file = tmp_path / "note.txt"
    text_file.write_text("not image")
    with pytest.raises(ValueError, match="Unsupported image type"):
        image_part("note.txt", root=tmp_path)
