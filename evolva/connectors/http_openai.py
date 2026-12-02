from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from evolva.connectors.base import Capabilities, Capability, RunRequest, TargetAdapter, Trajectory
from evolva.connectors.retry import RETRYABLE_HTTP_STATUS, retry_after_from_error, sleep_before_retry

_BLOCKED_HOSTS = {"169.254.169.254", "metadata.google.internal"}


class TargetRequestError(RuntimeError):
    """Raised when the target cannot be reached or returns an unusable reply."""

    def __init__(self, message: str, *, code: str = "", hint: str = ""):
        super().__init__(message)
        self.code = code
        self.hint = hint


def request_error_hint(status: int, api_key_env: str = "") -> str:
    """Human-readable next step for common target HTTP failures."""
    if status == 401:
        source = f"（{api_key_env}）" if api_key_env else ""
        return f"鉴权失败：接入目标拒绝了凭据{source}，请检查 token 是否过期"
    if status == 403:
        return "鉴权失败：凭据没有访问该接入目标的权限"
    if status == 429:
        return "接入目标正在限流，请稍后重试或降低评测并发"
    return ""


class OpenAIHttpTarget(TargetAdapter):
    """Adapter for an already-running OpenAI-compatible agent endpoint."""

    kind = "http_openai"

    def __init__(
        self,
        base_url: str,
        *,
        model: str = "",
        api_key: str | None = None,
        api_key_env: str = "",
        timeout_s: int = 120,
        max_retries: int = 2,
        extra_headers: dict[str, str] | None = None,
    ):
        self.base_url = _normalize_base_url(base_url)
        _validate_url(self.base_url)
        self.model = model
        self.api_key_env = api_key_env
        self.api_key = api_key or (os.environ.get(api_key_env, "") if api_key_env else "")
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.extra_headers = dict(extra_headers or {})

    def capabilities(self) -> Capabilities:
        return Capabilities(
            caps=frozenset({Capability.RUN}),
            lifecycle="external",
            protocol="openai_chat",
            version="1",
        )

    def run(self, request: RunRequest) -> Trajectory:
        started = time.time()
        payload = {
            "model": self.model or request.metadata.get("model", ""),
            "messages": request.messages,
            "stream": False,
        }
        if not payload["model"]:
            payload.pop("model")
        data, headers = self._post("/chat/completions", payload, timeout=request.timeout_s)
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
        tool_calls = [dict(item) for item in message.get("tool_calls") or [] if isinstance(item, dict)]
        usage = dict(data.get("usage") or {})
        return Trajectory(
            answer=str(content or ""),
            tool_calls=tool_calls,
            usage=usage,
            latency_ms=int((time.time() - started) * 1000),
            model=str(data.get("model") or payload.get("model", "")),
            raw={
                "finish_reason": choice.get("finish_reason"),
                "status_headers": headers,
                # OpenAI chat always reports tool_calls; an empty list means the
                # model chose not to call a tool, not that calls are unavailable.
                "_ease": {
                    "tool_calls_available": True,
                    "request_chars": len(json.dumps(payload, ensure_ascii=False)),
                },
            },
        )

    def health(self) -> bool:
        try:
            self._request("GET", "/models", None, timeout=5)
            return True
        except Exception:
            return False

    def _post(self, path: str, payload: dict[str, Any], *, timeout: int) -> tuple[dict[str, Any], dict[str, str]]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                raw, headers = self._request("POST", path, body, timeout=timeout)
                return json.loads(raw.decode("utf-8")), headers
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
                if attempt >= self.max_retries:
                    raise TargetRequestError(
                        f"target unreachable: {exc}",
                        code="TARGET_UNREACHABLE",
                        hint="无法连接接入目标，请确认服务已启动且地址、端口正确",
                    ) from exc
                sleep_before_retry(attempt)
        raise TargetRequestError(f"target request failed: {last_error}")

    def _request(self, method: str, path: str, body: bytes | None, *, timeout: int) -> tuple[bytes, dict[str, str]]:
        url = self.base_url + path
        request = urllib.request.Request(url, data=body, method=method)
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json")
        if self.api_key:
            request.add_header("Authorization", f"Bearer {self.api_key}")
        for key, value in self.extra_headers.items():
            request.add_header(key, value)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read(), dict(response.headers.items())


def _normalize_base_url(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    if not url:
        raise ValueError("base_url is required")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"unsupported target scheme: {parsed.scheme}")
    if not parsed.hostname:
        raise ValueError(f"invalid target url: {base_url}")
    return url


def _validate_url(url: str) -> None:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in _BLOCKED_HOSTS:
        raise ValueError(f"target host is blocked: {host}")
