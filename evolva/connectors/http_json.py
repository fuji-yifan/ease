from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any

from evolva.connectors.base import Capabilities, Capability, RunRequest, TargetAdapter, Trajectory
from evolva.connectors.http_openai import TargetRequestError, request_error_hint
from evolva.connectors.retry import RETRYABLE_HTTP_STATUS, retry_after_from_error, sleep_before_retry

_BLOCKED_HOSTS = {"169.254.169.254", "metadata.google.internal"}
_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
# Request-template slots that can carry the ephemeral shadow-verification overlay.
OVERLAY_SLOTS = ("messages", "overlay", "prompt")


class JsonHttpTarget(TargetAdapter):
    """Declarative adapter for custom HTTP chat routes (JSON or SSE).

    The manifest describes how to build the request and where to read the answer,
    so bespoke agent APIs can be evaluated without writing new connector code.
    """

    kind = "http_json"

    def __init__(
        self,
        base_url: str,
        *,
        spec: dict[str, Any] | None = None,
        model: str = "",
        api_key: str | None = None,
        api_key_env: str = "",
        timeout_s: int = 120,
        max_retries: int = 2,
        scenario_aliases: dict[str, str] | None = None,
    ):
        spec = dict(spec or {})
        self.base_url = _normalize_base_url(base_url)
        _validate_url(self.base_url)
        self.path = str(spec.get("path") or "/chat")
        self.method = str(spec.get("method") or "POST").upper()
        self.headers = {str(k): str(v) for k, v in dict(spec.get("headers") or {}).items()}
        self.request_spec = spec.get("request")
        self.response_spec = dict(spec.get("response") or {})
        self.stream_spec = _normalize_stream(spec.get("stream"))
        self.session_mode = str(spec.get("session") or "none").lower()
        self.health_path = str(spec.get("health_path") or "")
        self.model = model
        self.api_key_env = api_key_env
        self.api_key = api_key or (os.environ.get(api_key_env, "") if api_key_env else "")
        self.timeout_s = int(timeout_s)
        self.max_retries = max_retries
        self.scenario_aliases = {
            str(key): str(value) for key, value in dict(scenario_aliases or {}).items()
        }
        self._session_id = ""
        self._session_task_id = ""

    def capabilities(self) -> Capabilities:
        caps = {Capability.RUN}
        if self.stream_spec is not None:
            caps.add(Capability.STREAM)
        return Capabilities(caps=frozenset(caps), lifecycle="external", protocol="http_json", version="1")

    def run(self, request: RunRequest) -> Trajectory:
        started = time.time()
        if self.session_mode == "task" and request.task_id != self._session_task_id:
            # Session continuity is scoped to one task: its turns share the
            # captured session id, the next task starts a fresh conversation.
            self._session_id = ""
            self._session_task_id = request.task_id
        payload = self._build_payload(request)
        if self.stream_spec is not None:
            trajectory = self._run_stream(payload, request.timeout_s)
        else:
            trajectory = self._run_json(payload, request.timeout_s)
        trajectory.latency_ms = int((time.time() - started) * 1000)
        trajectory.model = trajectory.model or self.model
        trajectory.raw = dict(trajectory.raw or {})
        trajectory.raw["_ease"] = {
            # SSE chat routes can emit tool events opportunistically; JSON routes
            # only expose calls when the manifest maps a tool_calls path.
            "tool_calls_available": self.stream_spec is not None
            or bool(self.response_spec.get("tool_calls")),
            "request_chars": len(json.dumps(payload, ensure_ascii=False)),
        }
        return trajectory

    def health(self) -> bool:
        if not self.health_path:
            return True
        try:
            self._request("GET", self.health_path, None, timeout=5)
            return True
        except urllib.error.HTTPError:
            return True
        except Exception:
            return False

    # -- request building --------------------------------------------------

    def _build_payload(self, request: RunRequest) -> Any:
        overlay = str(request.metadata.get("ease_overlay") or "").strip()
        prompt = request.prompt
        values = {
            "prompt": prompt,
            "overlay": overlay,
            "task_id": request.task_id,
            "messages": request.messages,
            "model": self.model or str(request.metadata.get("model", "")),
            "session_id": self._session_id if self.session_mode in {"reuse", "task"} else "",
        }
        task = request.metadata.get("task")
        if isinstance(task, dict):
            # Let request templates address per-task fields, e.g. "${task.scenario}".
            task_values = dict(task)
            scenario = task_values.get("scenario")
            if isinstance(scenario, str) and scenario in self.scenario_aliases:
                task_values["scenario"] = self.scenario_aliases[scenario]
            values.update({f"task.{key}": value for key, value in task_values.items()})
        if self.request_spec is None:
            return {"message": _merge_overlay(prompt, overlay) if overlay else prompt}
        if overlay:
            # "${messages}" already carries the overlay as a system message;
            # "${overlay}" embeds it explicitly. Otherwise fold it into the prompt.
            if not _references(self.request_spec, "messages") and not _references(self.request_spec, "overlay"):
                if not _references(self.request_spec, "prompt"):
                    raise TargetRequestError(
                        "shadow overlay cannot be injected: http_json request template needs "
                        "${prompt}, ${messages} or ${overlay}"
                    )
                values["prompt"] = _merge_overlay(prompt, overlay)
        return _render(self.request_spec, values)

    # -- non-streaming -----------------------------------------------------

    def _run_json(self, payload: Any, timeout: int) -> Trajectory:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        data = self._post(body, timeout=timeout)
        answer = _first_path(data, self.response_spec.get("answer")) or _auto_answer(data)
        session_id = _first_path(data, self.response_spec.get("session_id"))
        if session_id:
            self._session_id = str(session_id)
        usage = _as_dict(_first_path(data, self.response_spec.get("usage")))
        tool_calls = _as_list(_first_path(data, self.response_spec.get("tool_calls")))
        return Trajectory(
            answer=str(answer or ""),
            tool_calls=[item for item in tool_calls if isinstance(item, dict)],
            usage=usage,
            raw=data if isinstance(data, dict) else {"data": data},
        )

    # -- SSE / NDJSON streaming -------------------------------------------

    def _run_stream(self, payload: Any, timeout: int) -> Trajectory:
        spec = self.stream_spec or {}
        fmt = spec.get("format", "sse")
        if fmt == "ndjson":
            payload = {**payload, "stream": True} if isinstance(payload, dict) else payload
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        lines = self._stream(body, timeout=timeout)
        deltas: list[str] = []
        answer = ""
        usage: dict[str, Any] = {}
        tools: dict[str, dict[str, Any]] = {}
        error = ""
        for event, data in _iter_events(lines, fmt):
            if event == spec.get("answer_event", "message"):
                value = _first_path(data, spec.get("answer_path", "content"))
                if value:
                    answer = str(value)
            elif event == spec.get("delta_event", "delta"):
                value = _first_path(data, spec.get("delta_path", "content"))
                if value:
                    deltas.append(str(value))
            elif event == spec.get("session_event", "session"):
                value = _first_path(data, spec.get("session_path", "sessionId"))
                if value:
                    self._session_id = str(value)
            elif event == spec.get("tool_start_event", "tool_start"):
                call_id = str(_first_path(data, spec.get("tool_id_path", "callId")) or "")
                tools[call_id or str(len(tools))] = {
                    "name": str(_first_path(data, spec.get("tool_name_path", "tool")) or ""),
                    "arguments": _first_path(data, spec.get("tool_args_path", "args")),
                }
            elif event == spec.get("tool_result_event", "tool_result"):
                call_id = str(_first_path(data, spec.get("tool_id_path", "callId")) or "")
                entry = tools.setdefault(call_id or str(len(tools)), {})
                entry.setdefault("name", str(_first_path(data, spec.get("tool_name_path", "tool")) or ""))
                entry["ok"] = _first_path(data, spec.get("tool_ok_path", "ok"))
                entry["summary"] = _first_path(data, spec.get("tool_summary_path", "summary"))
            elif event == spec.get("error_event", "error"):
                error = str(_first_path(data, spec.get("error_path", "message")) or data)
            elif event == spec.get("done_event", "done"):
                usage = _as_dict(_first_path(data, spec.get("usage_path", "usage")))
        answer = answer or "".join(deltas)
        if not answer and error:
            raise TargetRequestError(f"target streamed an error: {error}")
        tool_calls = [item for item in tools.values() if item.get("name")]
        return Trajectory(
            answer=answer,
            tool_calls=tool_calls,
            tool_logs=[f"{item.get('name')}: {item.get('summary', '')}".strip() for item in tool_calls],
            usage=_normalize_usage(usage),
        )

    # -- transport ---------------------------------------------------------

    def _post(self, body: bytes, *, timeout: int) -> Any:
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                raw, _headers = self._request(self.method, self.path, body, timeout=timeout)
                return json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code not in RETRYABLE_HTTP_STATUS or attempt >= self.max_retries:
                    detail = exc.read().decode("utf-8", errors="replace")[:500] if exc.fp else ""
                    raise TargetRequestError(
                        f"target returned HTTP {exc.code}: {detail}",
                        code=f"TARGET_HTTP_{exc.code}",
                        hint=request_error_hint(exc.code, self.api_key_env),
                    ) from exc
                sleep_before_retry(attempt, retry_after_from_error(exc))
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    raise TargetRequestError(
                        f"target request failed: {exc}",
                        code="TARGET_UNREACHABLE",
                        hint="无法连接接入目标，请确认服务已启动且地址、端口正确",
                    ) from exc
                sleep_before_retry(attempt)
        raise TargetRequestError(f"target request failed: {last_error}")

    def _stream(self, body: bytes, *, timeout: int) -> list[str]:
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            received = False
            request = self._build_request(self.method, self.path, body)
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    lines: list[str] = []
                    for line in response:
                        received = True
                        lines.append(line.decode("utf-8", errors="replace"))
                    return lines
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code not in RETRYABLE_HTTP_STATUS or attempt >= self.max_retries:
                    detail = exc.read().decode("utf-8", errors="replace")[:500] if exc.fp else ""
                    raise TargetRequestError(
                        f"target returned HTTP {exc.code}: {detail}",
                        code=f"TARGET_HTTP_{exc.code}",
                        hint=request_error_hint(exc.code, self.api_key_env),
                    ) from exc
                sleep_before_retry(attempt, retry_after_from_error(exc))
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                # Replaying an SSE response after any line was consumed could
                # duplicate events, so only retry failures before the first line.
                if received or attempt >= self.max_retries:
                    raise TargetRequestError(
                        f"target request failed: {exc}",
                        code="TARGET_UNREACHABLE",
                        hint="无法连接接入目标，请确认服务已启动且地址、端口正确",
                    ) from exc
                sleep_before_retry(attempt)
        raise TargetRequestError(f"target request failed: {last_error}")

    def _request(self, method: str, path: str, body: bytes | None, *, timeout: int) -> tuple[bytes, dict[str, str]]:
        request = self._build_request(method, path, body)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read(), dict(response.headers.items())

    def _build_request(self, method: str, path: str, body: bytes | None) -> urllib.request.Request:
        url = self.base_url + path
        request = urllib.request.Request(url, data=body, method=method)
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "text/event-stream, application/json")
        if self.api_key:
            request.add_header("Authorization", f"Bearer {self.api_key}")
        for key, value in self.headers.items():
            request.add_header(key, _expand_env(value))
        return request


# -- helpers ---------------------------------------------------------------


def request_template_supports_overlay(request_spec: Any) -> bool:
    """Whether a request template has a slot for the shadow overlay."""
    if request_spec is None:
        return True
    return any(_references(request_spec, name) for name in OVERLAY_SLOTS)


def _references(value: Any, name: str) -> bool:
    if isinstance(value, dict):
        return any(_references(item, name) for item in value.values())
    if isinstance(value, list):
        return any(_references(item, name) for item in value)
    if isinstance(value, str):
        return "${" + name + "}" in value
    return False


def _merge_overlay(prompt: str, overlay: str) -> str:
    return f"{overlay}\n\n{prompt}" if prompt else overlay


def _normalize_stream(value: Any) -> dict[str, Any] | None:
    if not value:
        return None
    if isinstance(value, str):
        return {"format": value}
    if isinstance(value, dict):
        if value.get("enabled") is False:
            return None
        return dict(value)
    return None


def _render(value: Any, ctx: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        return {str(key): _render(item, ctx) for key, item in value.items()}
    if isinstance(value, list):
        return [_render(item, ctx) for item in value]
    if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
        key = value[2:-1]
        if key in ctx:
            return ctx[key]
        if "." in key:
            # Missing namespaced value (e.g. a task without "scenario") renders empty.
            return ""
    if isinstance(value, str):
        return _ENV_PATTERN.sub(lambda m: str(ctx.get(m.group(1), os.environ.get(m.group(1), ""))), value)
    return value


def _expand_env(text: str) -> str:
    return _ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1), ""), text)


def _first_path(data: Any, path: Any) -> Any:
    if data is None:
        return None
    if not path:
        return None
    if isinstance(path, (int, float)):
        return data
    tokens: list[str] = []
    text = str(path).strip()
    if text.startswith("$"):
        text = text[1:]
    if text.startswith("/"):
        tokens = [part.replace("~1", "/").replace("~0", "~") for part in text.split("/")[1:]]
    else:
        text = text.lstrip(".")
        tokens = [part for part in re.split(r"\.|\[|\]", text) if part]
    current = data
    for token in tokens:
        if isinstance(current, dict):
            current = current.get(token)
        elif isinstance(current, list):
            try:
                current = current[int(token)]
            except (ValueError, IndexError):
                return None
        else:
            return None
        if current is None:
            return None
    return current


_AUTO_ANSWER_PATHS = (
    "answer",
    "content",
    "message",
    "reply",
    "response",
    "data.answer",
    "data.content",
    "data.message",
    "data.reply",
    "choices[0].message.content",
)


def _auto_answer(data: Any) -> Any:
    if isinstance(data, str):
        return data
    for path in _AUTO_ANSWER_PATHS:
        value = _first_path(data, path)
        if isinstance(value, str) and value:
            return value
    return ""


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _normalize_usage(usage: dict[str, Any]) -> dict[str, Any]:
    if not usage:
        return {}
    mapping = {
        "inputTokens": "prompt_tokens",
        "outputTokens": "completion_tokens",
        "input_tokens": "prompt_tokens",
        "output_tokens": "completion_tokens",
    }
    normalized: dict[str, Any] = {}
    for key, value in usage.items():
        normalized[mapping.get(key, key)] = value
    return normalized


def _iter_events(lines: list[str], fmt: str):
    if fmt == "ndjson":
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            event = str(data.get("event") or data.get("type") or "message") if isinstance(data, dict) else "message"
            yield event, data
        return
    event = ""
    chunks: list[str] = []
    for line in lines:
        text = line.rstrip("\r\n")
        if not text:
            if chunks:
                data = _load_json("\n".join(chunks))
                yield event or "message", data
            event, chunks = "", []
            continue
        if text.startswith(":"):
            continue
        if text.startswith("event:"):
            event = text[6:].strip()
        elif text.startswith("data:"):
            chunks.append(text[5:].lstrip())
    if chunks:
        yield event or "message", _load_json("\n".join(chunks))


def _load_json(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _normalize_base_url(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    if not url:
        raise ValueError("base_url is required")
    return url


def _validate_url(url: str) -> None:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"unsupported base_url scheme: {url}")
    if (parsed.hostname or "") in _BLOCKED_HOSTS:
        raise ValueError(f"refusing to connect to metadata host: {url}")
