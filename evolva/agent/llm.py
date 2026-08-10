from __future__ import annotations

import json
import socket
import time
import random
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from evolva.config import AgentConfig
from evolva.agent.redaction import Redactor


@dataclass
class LLMToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""


@dataclass
class LLMResponse:
    content: str
    raw: dict[str, Any] | None = None
    attempts: int = 1
    retries: int = 0
    usage: dict[str, Any] | None = None
    request_id: str = ""
    model: str = ""
    finish_reason: str = ""
    tool_calls: list[LLMToolCall] = field(default_factory=list)
    assistant_message: dict[str, Any] | None = None


class LLMError(RuntimeError):
    """Stable provider failure contract consumed by CLI/TUI recovery flows."""

    def __init__(
        self,
        message: str,
        *,
        kind: str,
        status_code: int | None = None,
        retryable: bool = False,
        request_id: str = "",
        attempts: int = 1,
        action: str = "Retry the request.",
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.retryable = retryable
        self.request_id = request_id
        self.attempts = attempts
        self.action = action

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "message": str(self),
            "status_code": self.status_code,
            "retryable": self.retryable,
            "request_id": self.request_id,
            "attempts": self.attempts,
            "action": self.action,
        }


class CancellationToken:
    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise RuntimeError("LLM request cancelled")


class OpenAICompatibleLLM:
    """Minimal OpenAI-compatible chat client using stdlib only."""

    def __init__(self, config: AgentConfig):
        self.config = config
        self._response_state = threading.local()

    @property
    def available(self) -> bool:
        return bool(self.config.api_key)

    @property
    def api_mode(self) -> str:
        configured = str(getattr(self.config, "llm_api_mode", "auto") or "auto").strip().lower()
        if configured in {"chat", "responses"}:
            return configured
        path = urllib.parse.urlsplit(self.config.base_url).path.rstrip("/").lower()
        return "responses" if path.endswith("/responses") else "chat"

    @property
    def endpoint(self) -> str:
        base = self.config.base_url.rstrip("/")
        if self.api_mode == "responses":
            if base.lower().endswith("/responses"):
                return base
            if base.lower().endswith("/chat/completions"):
                base = base[: -len("/chat/completions")]
            return base.rstrip("/") + "/responses"
        if base.lower().endswith("/chat/completions"):
            return base
        if base.lower().endswith("/responses"):
            base = base[: -len("/responses")]
        return base.rstrip("/") + "/chat/completions"

    def diagnostics(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "mode": self.api_mode,
            "endpoint": self.endpoint,
            "model": self.config.model,
            "timeout": self.config.request_timeout,
            "retries": self.config.llm_max_retries,
        }

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float | None = None,
        timeout: int | None = None,
        cancellation_token: CancellationToken | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        model: str | None = None,
        max_output_tokens: int | None = None,
    ) -> LLMResponse:
        if not self.available:
            raise LLMError(
                "OPENAI_API_KEY is not configured",
                kind="configuration",
                action="Open config with /config wizard.",
            )
        payload: dict[str, Any] = {
            "model": model or self.config.model,
            "messages": messages,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"
        if max_output_tokens is not None:
            payload["max_tokens"] = max(1, int(max_output_tokens))
        resolved_temperature = self.config.temperature if temperature is None else temperature
        if resolved_temperature is not None:
            payload["temperature"] = resolved_temperature
        request_timeout = int(timeout) if timeout is not None else int(self.config.request_timeout)
        attempts = max(1, 1 + int(getattr(self.config, "llm_max_retries", 0)))
        for attempt in range(attempts):
            if cancellation_token is not None:
                cancellation_token.raise_if_cancelled()
            try:
                raw = self._post_chat(payload, request_timeout)
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                if payload.get("temperature") is not None and self._temperature_must_be_default(exc.code, body):
                    retry_payload = dict(payload)
                    retry_payload.pop("temperature", None)
                    try:
                        raw = self._post_chat(retry_payload, request_timeout)
                    except urllib.error.HTTPError as retry_exc:
                        retry_body = retry_exc.read().decode("utf-8", errors="replace")
                        raise self._http_error(retry_exc, retry_body, attempts=attempt + 2) from retry_exc
                    except Exception:
                        raise
                    return self._response(raw, attempts=attempt + 2, retries=attempt + 1)
                if self._is_retryable_http(exc.code) and attempt + 1 < attempts:
                    self._sleep_before_retry(attempt, self._retry_after(exc), cancellation_token)
                    continue
                raise self._http_error(exc, body, attempts=attempt + 1) from exc
            except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
                if attempt + 1 < attempts:
                    self._sleep_before_retry(attempt, cancellation_token=cancellation_token)
                    continue
                raise self._network_error(exc, attempts=attempts) from exc
            if cancellation_token is not None:
                cancellation_token.raise_if_cancelled()
            return self._response(raw, attempts=attempt + 1, retries=attempt)
        raise LLMError(
            f"LLM request failed after {attempts} attempt(s)",
            kind="provider",
            retryable=True,
            attempts=attempts,
        )

    def probe(self, *, timeout: int = 15) -> dict[str, Any]:
        """Exercise the configured endpoint with a bounded, minimal request."""

        started = time.monotonic()
        response = self.chat(
            [{"role": "user", "content": "Reply with OK."}],
            temperature=0.0,
            timeout=max(1, int(timeout)),
            max_output_tokens=1,
        )
        return {
            **self.diagnostics(),
            "ok": True,
            "latency_ms": max(0, int((time.monotonic() - started) * 1000)),
            "request_id": response.request_id,
            "response_model": response.model,
        }

    def chat_json(
        self,
        messages: list[dict[str, Any]],
        *,
        required_keys: list[str] | None = None,
        schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        attempts = max(1, 1 + int(getattr(self.config, "llm_structured_retries", 1)))
        repair_messages = list(messages)
        last_error = "LLM response did not contain a JSON object"
        for attempt in range(attempts):
            response = self.chat(repair_messages, **kwargs)
            data = extract_json_object(response.content)
            if data is not None:
                errors = validate_json_object(data, required_keys=required_keys, schema=schema)
                if not errors:
                    return data
                last_error = "; ".join(errors)
            if attempt + 1 >= attempts:
                break
            repair_messages = [
                *messages,
                {"role": "assistant", "content": response.content},
                {
                    "role": "user",
                    "content": (
                        "Return only one corrected JSON object. Do not add markdown. "
                        f"Validation error: {last_error}"
                    ),
                },
            ]
            kwargs = {**kwargs, "temperature": 0.0}
        raise RuntimeError(last_error)

    def chat_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        on_chunk: Callable[[str], None] | None = None,
        temperature: float | None = None,
        timeout: int | None = None,
        cancellation_token: CancellationToken | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        model: str | None = None,
    ) -> LLMResponse:
        """Stream with bounded pre-output retries and no partial replay."""

        max_attempts = max(1, 1 + int(getattr(self.config, "llm_max_retries", 0)))
        transient_attempts = 0
        request_attempt = 0
        emitted_chunks = 0
        omit_temperature = False
        resolved_temperature = self.config.temperature if temperature is None else temperature

        def emit(chunk: str) -> None:
            nonlocal emitted_chunks
            emitted_chunks += 1
            if on_chunk is not None:
                on_chunk(chunk)

        while transient_attempts < max_attempts:
            request_attempt += 1
            try:
                return self._chat_stream_once(
                    messages,
                    on_chunk=emit,
                    temperature=temperature,
                    timeout=timeout,
                    cancellation_token=cancellation_token,
                    tools=tools,
                    tool_choice=tool_choice,
                    model=model,
                    request_attempt=request_attempt,
                    omit_temperature=omit_temperature,
                )
            except LLMError as exc:
                if (
                    emitted_chunks == 0
                    and not omit_temperature
                    and resolved_temperature is not None
                    and self._temperature_must_be_default(exc.status_code or 0, str(exc))
                ):
                    omit_temperature = True
                    continue
                transient_attempts += 1
                if exc.retryable and emitted_chunks == 0 and transient_attempts < max_attempts:
                    self._sleep_before_retry(transient_attempts - 1, cancellation_token=cancellation_token)
                    continue
                raise
        raise LLMError(
            f"LLM streaming request failed after {request_attempt} attempt(s)",
            kind="provider",
            retryable=True,
            attempts=request_attempt,
        )

    def _chat_stream_once(
        self,
        messages: list[dict[str, Any]],
        *,
        on_chunk: Callable[[str], None] | None = None,
        temperature: float | None = None,
        timeout: int | None = None,
        cancellation_token: CancellationToken | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        model: str | None = None,
        request_attempt: int = 1,
        omit_temperature: bool = False,
    ) -> LLMResponse:
        """Perform one Chat Completions or Responses SSE request."""

        if not self.available:
            raise LLMError(
                "OPENAI_API_KEY is not configured",
                kind="configuration",
                action="Open config with /config wizard.",
            )
        payload: dict[str, Any] = {
            "model": model or self.config.model,
            "messages": messages,
            "stream": True,
        }
        if self.api_mode == "chat":
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"
        resolved_temperature = self.config.temperature if temperature is None else temperature
        if resolved_temperature is not None and not omit_temperature:
            payload["temperature"] = resolved_temperature
        request_timeout = int(timeout) if timeout is not None else int(self.config.request_timeout)
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(self._provider_payload(payload)).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.config.api_key}",
                "Accept": "text/event-stream",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        chunks: list[str] = []
        usage: dict[str, Any] | None = None
        response_model = model or self.config.model
        finish_reason = ""
        completed_response: dict[str, Any] | None = None
        tool_buffers: dict[int, dict[str, str]] = {}
        consumed = 0
        limit = max(1024, int(getattr(self.config, "llm_max_response_bytes", 10_000_000)))
        if cancellation_token is not None:
            cancellation_token.raise_if_cancelled()
        try:
            with urllib.request.urlopen(req, timeout=request_timeout) as resp:
                headers = getattr(resp, "headers", {})
                response_headers = {str(key).lower(): str(value) for key, value in getattr(headers, "items", lambda: [])()}
                request_id = str(response_headers.get("x-request-id") or "")
                for raw_line in resp:
                    if cancellation_token is not None:
                        cancellation_token.raise_if_cancelled()
                    consumed += len(raw_line)
                    if consumed > limit:
                        raise RuntimeError(f"LLM streaming response exceeded {limit} bytes")
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line.removeprefix("data:").strip()
                    if not data or data == "[DONE]":
                        continue
                    event = json.loads(data)
                    if self.api_mode == "responses":
                        event_type = str(event.get("type") or "")
                        if event_type == "response.output_text.delta":
                            content = event.get("delta")
                            if isinstance(content, str) and content:
                                chunks.append(content)
                                if on_chunk is not None:
                                    on_chunk(content)
                        elif event_type in {"response.output_item.added", "response.output_item.done"}:
                            item = event.get("item")
                            if isinstance(item, dict) and item.get("type") == "function_call":
                                index = int(event.get("output_index", len(tool_buffers)))
                                tool_buffers[index] = {
                                    "id": str(item.get("call_id") or item.get("id") or f"call_{index}"),
                                    "name": str(item.get("name") or ""),
                                    "arguments": str(item.get("arguments") or tool_buffers.get(index, {}).get("arguments", "")),
                                }
                        elif event_type == "response.function_call_arguments.delta":
                            index = int(event.get("output_index", 0))
                            buffer = tool_buffers.setdefault(index, {"id": str(event.get("item_id") or f"call_{index}"), "name": "", "arguments": ""})
                            buffer["arguments"] += str(event.get("delta") or "")
                        elif event_type == "response.completed" and isinstance(event.get("response"), dict):
                            completed_response = event["response"]
                            usage = completed_response.get("usage") if isinstance(completed_response.get("usage"), dict) else usage
                            response_model = str(completed_response.get("model") or response_model)
                            finish_reason = str(completed_response.get("status") or finish_reason)
                        continue
                    if isinstance(event.get("usage"), dict):
                        usage = event["usage"]
                    response_model = str(event.get("model") or response_model)
                    choices = event.get("choices")
                    if not isinstance(choices, list) or not choices:
                        continue
                    choice = choices[0] if isinstance(choices[0], dict) else {}
                    finish_reason = str(choice.get("finish_reason") or finish_reason)
                    raw_delta = choice.get("delta")
                    delta: dict[str, Any] = dict(raw_delta) if isinstance(raw_delta, dict) else {}
                    content = delta.get("content")
                    if isinstance(content, str) and content:
                        chunks.append(content)
                        if on_chunk is not None:
                            on_chunk(content)
                    for raw_call in delta.get("tool_calls", []):
                        if not isinstance(raw_call, dict):
                            continue
                        index = int(raw_call.get("index", 0))
                        buffer = tool_buffers.setdefault(index, {"id": "", "name": "", "arguments": ""})
                        if raw_call.get("id"):
                            buffer["id"] = str(raw_call["id"])
                        function = raw_call.get("function")
                        if isinstance(function, dict):
                            buffer["name"] += str(function.get("name") or "")
                            buffer["arguments"] += str(function.get("arguments") or "")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise self._http_error(exc, body, attempts=request_attempt) from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
            raise self._network_error(exc, attempts=request_attempt, streaming=True) from exc
        if completed_response is not None:
            normalized = self._responses_response(
                completed_response,
                attempts=request_attempt,
                retries=max(0, request_attempt - 1),
            )
            normalized.content = "".join(chunks) or normalized.content
            normalized.request_id = request_id or normalized.request_id
            if not normalized.tool_calls:
                normalized.tool_calls = self._stream_tool_calls(tool_buffers)
            return normalized
        tool_calls = self._stream_tool_calls(tool_buffers)
        assistant_message = {
            "role": "assistant",
            "content": "".join(chunks) or None,
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.raw_arguments},
                }
                for call in tool_calls
            ],
        }
        return LLMResponse(
            content="".join(chunks),
            attempts=request_attempt,
            retries=max(0, request_attempt - 1),
            usage=usage,
            request_id=request_id,
            model=response_model,
            finish_reason=finish_reason,
            tool_calls=tool_calls,
            assistant_message=assistant_message,
        )

    def _post_chat(self, payload: dict[str, Any], request_timeout: int) -> dict[str, Any]:
        data = json.dumps(self._provider_payload(payload)).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint,
            data=data,
            headers={
                "Authorization": f"Bearer {self.config.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=request_timeout) as resp:
            headers = getattr(resp, "headers", {})
            self._response_state.headers = {str(key).lower(): str(value) for key, value in getattr(headers, "items", lambda: [])()}
            limit = max(1024, int(getattr(self.config, "llm_max_response_bytes", 10_000_000)))
            try:
                body = resp.read(limit + 1)
            except TypeError:  # Compatibility with small test/provider response shims.
                body = resp.read()
            if len(body) > limit:
                raise RuntimeError(f"LLM response exceeded {limit} bytes")
            return json.loads(body.decode("utf-8"))

    def _content_from_raw(self, raw: dict[str, Any]) -> str:
        if self.api_mode == "responses" or isinstance(raw.get("output"), list):
            return self._responses_content(raw)
        try:
            content = raw["choices"][0]["message"].get("content")
            return content if isinstance(content, str) else ""
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("LLM response missing choices[0].message.content") from exc

    def _response(self, raw: dict[str, Any], *, attempts: int, retries: int) -> LLMResponse:
        if self.api_mode == "responses" or isinstance(raw.get("output"), list):
            return self._responses_response(raw, attempts=attempts, retries=retries)
        choice = raw.get("choices", [{}])[0] if isinstance(raw.get("choices"), list) and raw.get("choices") else {}
        message = choice.get("message", {}) if isinstance(choice, dict) else {}
        message = message if isinstance(message, dict) else {}
        tool_calls = self._tool_calls_from_message(message)
        usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else None
        headers = getattr(self._response_state, "headers", {})
        request_id = str(headers.get("x-request-id") or raw.get("id") or "")
        return LLMResponse(
            content=self._content_from_raw(raw),
            raw=raw,
            attempts=attempts,
            retries=retries,
            usage=usage,
            request_id=request_id,
            model=str(raw.get("model") or self.config.model),
            finish_reason=str(choice.get("finish_reason") or "") if isinstance(choice, dict) else "",
            tool_calls=tool_calls,
            assistant_message=message,
        )

    def _provider_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.api_mode != "responses":
            return payload
        raw_messages = payload.get("messages")
        messages: list[Any] = raw_messages if isinstance(raw_messages, list) else []
        instructions: list[str] = []
        input_items: list[dict[str, Any]] = []
        for raw_message in messages:
            if not isinstance(raw_message, dict):
                continue
            role = str(raw_message.get("role") or "user")
            content = raw_message.get("content")
            if role == "system":
                if content:
                    instructions.append(str(content))
                continue
            if role == "tool":
                input_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": str(raw_message.get("tool_call_id") or ""),
                        "output": str(content or ""),
                    }
                )
                continue
            tool_calls = raw_message.get("tool_calls")
            if role == "assistant" and isinstance(tool_calls, list):
                if content:
                    input_items.append({"role": "assistant", "content": self._responses_content_input(content)})
                for raw_call in tool_calls:
                    function = raw_call.get("function", {}) if isinstance(raw_call, dict) else {}
                    if not isinstance(function, dict):
                        continue
                    input_items.append(
                        {
                            "type": "function_call",
                            "call_id": str(raw_call.get("id") or ""),
                            "name": str(function.get("name") or ""),
                            "arguments": str(function.get("arguments") or "{}"),
                        }
                    )
                continue
            input_items.append({"role": role, "content": self._responses_content_input(content)})
        converted: dict[str, Any] = {
            "model": payload.get("model"),
            "input": input_items,
        }
        if instructions:
            converted["instructions"] = "\n\n".join(instructions)
        if "temperature" in payload:
            converted["temperature"] = payload["temperature"]
        if "max_tokens" in payload:
            converted["max_output_tokens"] = payload["max_tokens"]
        if payload.get("stream"):
            converted["stream"] = True
        if isinstance(payload.get("tools"), list):
            converted["tools"] = [self._responses_tool(item) for item in payload["tools"] if isinstance(item, dict)]
            converted["tool_choice"] = payload.get("tool_choice", "auto")
        return converted

    @staticmethod
    def _responses_content_input(content: Any) -> Any:
        if not isinstance(content, list):
            return "" if content is None else content
        converted: list[dict[str, Any]] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                converted.append({"type": "input_text", "text": str(item.get("text") or "")})
            elif item.get("type") == "image_url":
                raw_url = item.get("image_url")
                url = raw_url.get("url") if isinstance(raw_url, dict) else raw_url
                converted.append({"type": "input_image", "image_url": str(url or "")})
            else:
                converted.append(dict(item))
        return converted

    @staticmethod
    def _responses_tool(tool: dict[str, Any]) -> dict[str, Any]:
        function = tool.get("function")
        if tool.get("type") != "function" or not isinstance(function, dict):
            return dict(tool)
        converted: dict[str, Any] = {
            "type": "function",
            "name": str(function.get("name") or ""),
            "description": str(function.get("description") or ""),
            "parameters": function.get("parameters") if isinstance(function.get("parameters"), dict) else {"type": "object"},
        }
        if "strict" in function:
            converted["strict"] = bool(function["strict"])
        return converted

    @staticmethod
    def _responses_content(raw: dict[str, Any]) -> str:
        output_text = raw.get("output_text")
        if isinstance(output_text, str):
            return output_text
        chunks: list[str] = []
        for item in raw.get("output", []):
            if not isinstance(item, dict) or item.get("type") != "message":
                continue
            for part in item.get("content", []):
                if not isinstance(part, dict):
                    continue
                text = part.get("text")
                if part.get("type") in {"output_text", "text"} and isinstance(text, str):
                    chunks.append(text)
        return "".join(chunks)

    def _responses_response(self, raw: dict[str, Any], *, attempts: int, retries: int) -> LLMResponse:
        calls: list[LLMToolCall] = []
        for index, item in enumerate(raw.get("output", [])):
            if not isinstance(item, dict) or item.get("type") != "function_call":
                continue
            name = str(item.get("name") or "").strip()
            raw_arguments = item.get("arguments")
            raw_arguments = raw_arguments if isinstance(raw_arguments, str) else json.dumps(raw_arguments or {})
            try:
                arguments = json.loads(raw_arguments)
            except json.JSONDecodeError:
                arguments = {}
            if name and isinstance(arguments, dict):
                calls.append(
                    LLMToolCall(
                        str(item.get("call_id") or item.get("id") or f"call_{index}"),
                        name,
                        arguments,
                        raw_arguments,
                    )
                )
        headers = getattr(self._response_state, "headers", {})
        return LLMResponse(
            content=self._responses_content(raw),
            raw=raw,
            attempts=attempts,
            retries=retries,
            usage=raw.get("usage") if isinstance(raw.get("usage"), dict) else None,
            request_id=str(headers.get("x-request-id") or raw.get("id") or ""),
            model=str(raw.get("model") or self.config.model),
            finish_reason=str(raw.get("status") or ""),
            tool_calls=calls,
        )

    @staticmethod
    def _stream_tool_calls(buffers: dict[int, dict[str, str]]) -> list[LLMToolCall]:
        calls: list[LLMToolCall] = []
        for index, buffer in sorted(buffers.items()):
            name = buffer.get("name", "").strip()
            raw_arguments = buffer.get("arguments", "") or "{}"
            try:
                arguments = json.loads(raw_arguments)
            except json.JSONDecodeError:
                arguments = {}
            if name and isinstance(arguments, dict):
                calls.append(LLMToolCall(buffer.get("id") or f"call_{index}", name, arguments, raw_arguments))
        return calls

    def _http_error(self, exc: urllib.error.HTTPError, body: str, *, attempts: int) -> LLMError:
        status = int(exc.code)
        headers = {str(key).lower(): str(value) for key, value in getattr(getattr(exc, "headers", {}), "items", lambda: [])()}
        request_id = str(headers.get("x-request-id") or headers.get("request-id") or "")
        configured_secret = str(self.config.api_key or "")
        body_without_configured_secret = body.replace(configured_secret, "[REDACTED:api_key]") if configured_secret else body
        safe_body = Redactor(max_string_chars=2000).redact_text(body_without_configured_secret)
        if status in {401, 403}:
            kind, action = "authentication", "Open config and verify the API key, endpoint, and provider authorization."
        elif status == 429:
            kind, action = "rate_limit", "Retry after the provider limit resets or switch model/provider."
        elif status == 408:
            kind, action = "timeout", "Retry or increase the provider request timeout."
        elif status >= 500:
            kind, action = "provider", "Retry the request or switch to a fallback model/provider."
        else:
            kind, action = "request", "Check the model, request payload, and provider compatibility."
        return LLMError(
            f"LLM HTTP {status}: {safe_body}",
            kind=kind,
            status_code=status,
            retryable=self._is_retryable_http(status),
            request_id=request_id,
            attempts=attempts,
            action=action,
        )

    @staticmethod
    def _network_error(exc: BaseException, *, attempts: int, streaming: bool = False) -> LLMError:
        reason = getattr(exc, "reason", exc)
        is_timeout = isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower()
        kind = "timeout" if is_timeout else "network"
        prefix = "LLM streaming request failed" if streaming else f"LLM request failed after {attempts} attempt(s)"
        action = "Retry or increase the request timeout." if is_timeout else "Check network access, DNS, proxy, and the provider base URL, then retry."
        return LLMError(
            f"{prefix}: {reason}",
            kind=kind,
            retryable=True,
            attempts=attempts,
            action=action,
        )

    def _tool_calls_from_message(self, message: dict[str, Any]) -> list[LLMToolCall]:
        calls: list[LLMToolCall] = []
        raw_calls = message.get("tool_calls")
        if not isinstance(raw_calls, list):
            return calls
        for index, raw_call in enumerate(raw_calls):
            if not isinstance(raw_call, dict):
                continue
            function = raw_call.get("function")
            if not isinstance(function, dict):
                continue
            name = str(function.get("name") or "").strip()
            raw_arguments = function.get("arguments")
            raw_arguments = raw_arguments if isinstance(raw_arguments, str) else json.dumps(raw_arguments or {})
            try:
                arguments = json.loads(raw_arguments)
            except json.JSONDecodeError:
                arguments = {}
            if name and isinstance(arguments, dict):
                calls.append(LLMToolCall(str(raw_call.get("id") or f"call_{index}"), name, arguments, raw_arguments))
        return calls

    def _sleep_before_retry(
        self,
        attempt: int,
        retry_after: float | None = None,
        cancellation_token: CancellationToken | None = None,
    ) -> None:
        backoff = max(0.0, float(getattr(self.config, "llm_retry_backoff", 0.25)))
        jitter = max(0.0, float(getattr(self.config, "llm_retry_jitter", 0.1)))
        delay = retry_after if retry_after is not None else backoff * (2**attempt)
        if delay > 0:
            remaining = min(delay + random.uniform(0.0, jitter), 30.0)
            while remaining > 0:
                if cancellation_token is not None:
                    cancellation_token.raise_if_cancelled()
                interval = min(0.1, remaining)
                time.sleep(interval)
                remaining -= interval

    @staticmethod
    def _retry_after(exc: urllib.error.HTTPError) -> float | None:
        value = getattr(exc, "headers", {}).get("Retry-After") if getattr(exc, "headers", None) else None
        try:
            return max(0.0, float(value)) if value is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _is_retryable_http(status_code: int) -> bool:
        return status_code in {408, 429, 500, 502, 503, 504}

    @staticmethod
    def _temperature_must_be_default(status_code: int, body: str) -> bool:
        if status_code != 400:
            return False
        lowered = body.lower()
        return "temperature" in lowered and ("unsupported" in lowered or "default" in lowered)


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract the first JSON object from a model response."""
    text = text.strip()
    if text.startswith("```"):
        parts = text.split("```")
        for part in parts:
            candidate = part.strip()
            if candidate.startswith("json"):
                candidate = candidate[4:].strip()
            if candidate.startswith("{"):
                text = candidate
                break
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for i, ch in enumerate(text[start:], start=start):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : i + 1])
                except json.JSONDecodeError:
                    return None
    return None


def validate_json_object(
    data: dict[str, Any],
    *,
    required_keys: list[str] | None = None,
    schema: dict[str, Any] | None = None,
) -> list[str]:
    """Validate the useful subset of JSON Schema needed by agent actions."""

    errors: list[str] = []
    missing = [key for key in required_keys or [] if key not in data]
    if missing:
        errors.append(f"LLM JSON response missing required keys: {', '.join(missing)}")
    if schema:
        _validate_schema_value(data, schema, "$", errors)
    return errors


def _validate_schema_value(value: Any, schema: dict[str, Any], path: str, errors: list[str]) -> None:
    expected_type = schema.get("type")
    type_map: dict[str, type[Any] | tuple[type[Any], ...]] = {
        "object": dict,
        "array": list,
        "string": str,
        "number": (int, float),
        "integer": int,
        "boolean": bool,
        "null": type(None),
    }
    expected = type_map.get(str(expected_type)) if expected_type else None
    if expected is not None and (not isinstance(value, expected) or expected_type in {"number", "integer"} and isinstance(value, bool)):
        errors.append(f"{path} must be {expected_type}")
        return
    if "enum" in schema and value not in schema.get("enum", []):
        errors.append(f"{path} must be one of {schema['enum']}")
    if isinstance(value, dict):
        required = [str(key) for key in schema.get("required", [])]
        for key in required:
            if key not in value:
                errors.append(f"{path}.{key} is required")
        properties = schema.get("properties", {})
        if isinstance(properties, dict):
            for key, child_schema in properties.items():
                if key in value and isinstance(child_schema, dict):
                    _validate_schema_value(value[key], child_schema, f"{path}.{key}", errors)
            if schema.get("additionalProperties") is False:
                extras = sorted(str(key) for key in value if key not in properties)
                if extras:
                    errors.append(f"{path} has unsupported properties: {', '.join(extras)}")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            _validate_schema_value(item, schema["items"], f"{path}[{index}]", errors)
