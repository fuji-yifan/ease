from __future__ import annotations

import urllib.error
from email.message import Message

import pytest

from evolva.connectors import retry
from evolva.connectors.http_json import JsonHttpTarget
from evolva.connectors.http_openai import OpenAIHttpTarget
from evolva.connectors.http_openai import TargetRequestError as OpenAITargetError
from evolva.connectors.http_json import TargetRequestError as JsonTargetError


def _http_error(code: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError("http://127.0.0.1:9/chat", code, "error", headers, None)


def _capture_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(retry.time, "sleep", lambda seconds: sleeps.append(seconds))
    return sleeps


def test_parse_retry_after_seconds_and_dates():
    assert retry.parse_retry_after("7") == 7.0
    assert retry.parse_retry_after("1.5") == 1.5
    assert retry.parse_retry_after("-3") is None
    assert retry.parse_retry_after("not-a-date") is None
    assert retry.parse_retry_after(None) is None
    # An HTTP-date in the past clamps to zero rather than going negative.
    assert retry.parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0


def test_retry_delay_prefers_retry_after_and_caps():
    assert retry.retry_delay(0, 12) == 12.0
    assert retry.retry_delay(0, 120) == 30.0
    assert retry.retry_delay(0) == 1.0
    assert retry.retry_delay(3) == 4.0
    assert retry.retry_delay(10) == 4.0


def _json_target(max_retries: int = 2) -> JsonHttpTarget:
    return JsonHttpTarget("http://127.0.0.1:9", max_retries=max_retries)


def test_json_post_honours_retry_after(monkeypatch: pytest.MonkeyPatch):
    target = _json_target(max_retries=1)
    sleeps = _capture_sleeps(monkeypatch)
    calls = {"n": 0}

    def fake_request(method, path, body, *, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _http_error(429, "7")
        return b'{"answer": "ok"}', {}

    monkeypatch.setattr(target, "_request", fake_request)

    assert target._post(b"{}", timeout=5) == {"answer": "ok"}
    assert calls["n"] == 2
    assert sleeps == [7.0]


def test_json_post_retries_network_errors_with_backoff(monkeypatch: pytest.MonkeyPatch):
    target = _json_target(max_retries=2)
    sleeps = _capture_sleeps(monkeypatch)
    calls = {"n": 0}

    def fake_request(method, path, body, *, timeout):
        calls["n"] += 1
        if calls["n"] < 3:
            raise urllib.error.URLError("connection refused")
        return b"{}", {}

    monkeypatch.setattr(target, "_request", fake_request)

    target._post(b"{}", timeout=5)
    assert sleeps == [1.0, 2.0]


def test_json_post_stops_on_non_retryable_status(monkeypatch: pytest.MonkeyPatch):
    target = _json_target(max_retries=2)
    sleeps = _capture_sleeps(monkeypatch)
    calls = {"n": 0}

    def fake_request(method, path, body, *, timeout):
        calls["n"] += 1
        raise _http_error(401)

    monkeypatch.setattr(target, "_request", fake_request)

    with pytest.raises(JsonTargetError) as excinfo:
        target._post(b"{}", timeout=5)
    assert excinfo.value.code == "TARGET_HTTP_401"
    assert calls["n"] == 1
    assert sleeps == []


class _FakeResponse:
    def __init__(self, lines: list[bytes], fail_after: int | None = None):
        self._lines = lines
        self._fail_after = fail_after

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def __iter__(self):
        for index, line in enumerate(self._lines):
            if self._fail_after is not None and index >= self._fail_after:
                raise OSError("connection reset mid-stream")
            yield line


def test_stream_retries_before_first_line(monkeypatch: pytest.MonkeyPatch):
    target = _json_target(max_retries=1)
    sleeps = _capture_sleeps(monkeypatch)
    calls = {"n": 0}

    def fake_urlopen(request, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _http_error(503, "2")
        return _FakeResponse([b"data: {}\n", b"\n"])

    monkeypatch.setattr("evolva.connectors.http_json.urllib.request.urlopen", fake_urlopen)

    assert target._stream(b"{}", timeout=5) == ["data: {}\n", "\n"]
    assert calls["n"] == 2
    assert sleeps == [2.0]


def test_stream_does_not_replay_after_receiving_lines(monkeypatch: pytest.MonkeyPatch):
    target = _json_target(max_retries=2)
    sleeps = _capture_sleeps(monkeypatch)
    calls = {"n": 0}

    def fake_urlopen(request, timeout=None):
        calls["n"] += 1
        return _FakeResponse([b"data: one\n", b"data: two\n"], fail_after=1)

    monkeypatch.setattr("evolva.connectors.http_json.urllib.request.urlopen", fake_urlopen)

    with pytest.raises(JsonTargetError) as excinfo:
        target._stream(b"{}", timeout=5)
    assert excinfo.value.code == "TARGET_UNREACHABLE"
    assert calls["n"] == 1
    assert sleeps == []


def test_stream_with_zero_retries_makes_single_attempt(monkeypatch: pytest.MonkeyPatch):
    target = _json_target(max_retries=0)
    sleeps = _capture_sleeps(monkeypatch)
    calls = {"n": 0}

    def fake_urlopen(request, timeout=None):
        calls["n"] += 1
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr("evolva.connectors.http_json.urllib.request.urlopen", fake_urlopen)

    with pytest.raises(JsonTargetError):
        target._stream(b"{}", timeout=5)
    assert calls["n"] == 1
    assert sleeps == []


def test_openai_post_honours_retry_after(monkeypatch: pytest.MonkeyPatch):
    target = OpenAIHttpTarget("http://127.0.0.1:9/v1", model="echo", max_retries=1)
    sleeps = _capture_sleeps(monkeypatch)
    calls = {"n": 0}

    def fake_request(method, path, body, *, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _http_error(429, "3")
        return b'{"ok": true}', {}

    monkeypatch.setattr(target, "_request", fake_request)

    data, headers = target._post("/chat/completions", {}, timeout=5)
    assert data == {"ok": True}
    assert headers == {}
    assert sleeps == [3.0]


def test_openai_post_non_retryable_raises(monkeypatch: pytest.MonkeyPatch):
    target = OpenAIHttpTarget("http://127.0.0.1:9/v1", model="echo", max_retries=2)
    sleeps = _capture_sleeps(monkeypatch)

    def fake_request(method, path, body, *, timeout):
        raise _http_error(400)

    monkeypatch.setattr(target, "_request", fake_request)

    with pytest.raises(OpenAITargetError):
        target._post("/chat/completions", {}, timeout=5)
    assert sleeps == []
