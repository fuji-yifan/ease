from __future__ import annotations

import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from evolva.connectors.base import Capabilities, Capability, RunRequest, TargetAdapter, Trajectory
from evolva.connectors.http_openai import OpenAIHttpTarget
from evolva.connectors.process_http import ProcessHttpTarget
from evolva.eval.harness import EvalHarness
from evolva.eval.scorers import ScoreCheck, ScoreReport
from evolva.project.manifest import ProjectSpec


class RecordingTarget(TargetAdapter):
    kind = "recording"

    def __init__(self, answer: str = "hello world"):
        self.answer = answer
        self.requests: list[RunRequest] = []

    def capabilities(self) -> Capabilities:
        return Capabilities(caps=frozenset({Capability.RUN}), protocol="recording", version="1")

    def run(self, request: RunRequest) -> Trajectory:
        self.requests.append(request)
        return Trajectory(
            answer=self.answer,
            usage={"prompt_tokens": 10, "completion_tokens": 5},
            latency_ms=12,
            model="stub-model",
        )


def test_capabilities_roundtrip():
    caps = Capabilities(caps=frozenset({Capability.RUN, Capability.TRACE}), lifecycle="managed", protocol="mcp", version="2")
    assert caps.has(Capability.RUN)
    assert not caps.has(Capability.SESSION)
    payload = caps.to_dict()
    assert payload == {"caps": ["run", "trace"], "lifecycle": "managed", "protocol": "mcp", "version": "2"}


def test_score_report_skipped_checks_do_not_reduce_score():
    report = ScoreReport(
        checks=[
            ScoreCheck("contains", True, weight=1.0),
            ScoreCheck("trace_event", False, "trace", skipped=True, skip_reason="no trace"),
        ]
    )
    assert report.score == 1.0
    assert report.passed
    assert report.booleans() == {"contains": True}
    assert report.dimensions() == {"quality": 1.0}

    fully_skipped = ScoreReport(checks=[ScoreCheck("trace_event", False, "trace", skipped=True, skip_reason="no trace")])
    assert fully_skipped.skipped
    assert fully_skipped.booleans() == {}


def test_openai_http_target_reads_chat_completion():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            assert body["messages"][-1]["content"] == "ping"
            payload = {
                "model": "fake-model",
                "choices": [{"message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            }
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):  # silence test output
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        target = OpenAIHttpTarget(f"http://127.0.0.1:{server.server_port}/v1", model="fake-model")
        trajectory = target.run(RunRequest(task_id="t1", messages=[{"role": "user", "content": "ping"}]))
        assert trajectory.answer == "pong"
        assert trajectory.usage["prompt_tokens"] == 3
        assert trajectory.model == "fake-model"
        assert target.capabilities().protocol == "openai_chat"
    finally:
        server.shutdown()
        server.server_close()


def test_harness_external_target_scores_and_marks_unsupported_checks(temp_config):
    target = RecordingTarget()
    harness = EvalHarness(temp_config, target=target)
    assert harness.agent is None

    results = [
        harness.run_task({"id": "a", "input": "hi", "expected_contains": ["hello"]}),
        harness.run_task({"id": "b", "input": "hi", "expected_contains": ["nope"]}),
        harness.run_task({"id": "c", "input": "hi", "expected_trace_events": ["tool_call"]}),
        harness.run_task({"id": "d", "probe": "tool_route", "input": "x"}),
    ]

    assert results[0].passed and results[0].score == 1.0
    assert not results[1].passed
    assert results[2].skipped and results[2].skip_reason
    assert results[3].skipped and "tool/probe" in results[3].skip_reason

    payload = harness.report_payload(results, name="stub")
    summary = payload["summary"]
    assert payload["target"]["kind"] == "recording"
    assert summary["total"] == 4
    assert summary["passed"] == 1
    assert summary["failed"] == 1
    assert summary["skipped"] == 2
    assert summary["avg_score"] == 0.5
    assert payload["tasks"]["c"]["skipped"] is True


def test_harness_external_target_multi_turn_history(temp_config):
    target = RecordingTarget()
    harness = EvalHarness(temp_config, target=target)
    harness.run_task({"id": "multi", "turns": ["first", "second"], "expected_contains": ["hello"]})
    assert len(target.requests) == 2
    assert target.requests[1].messages == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "hello world"},
        {"role": "user", "content": "second"},
    ]


SERVER_SCRIPT = '''
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        payload = {
            "model": "echo",
            "choices": [{"message": {"role": "assistant", "content": "echo:" + body["messages"][-1]["content"]}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        return


HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
'''


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_project_manifest_builds_declared_target(tmp_path: Path):
    (tmp_path / "project.yaml").write_text(
        "\n".join(
            [
                "id: demo",
                "name: Demo Agent",
                f"root: {tmp_path}",
                "targets:",
                "  local_http:",
                "    type: http_openai",
                "    base_url: http://127.0.0.1:9999/v1",
                "    model: demo-model",
                "surfaces:",
                "  skills: ['skills/*.skill.md']",
                "safety:",
                "  deny_paths: ['.env']",
            ]
        ),
        encoding="utf-8",
    )
    spec = ProjectSpec.from_file(tmp_path / "project.yaml")
    assert spec.id == "demo"
    assert spec.root == tmp_path.resolve()
    assert ".env" in spec.safety["deny_paths"]
    target = spec.build_target("local_http")
    assert target.kind == "http_openai"
    assert target.model == "demo-model"


def test_process_http_target_starts_and_reaps(tmp_path: Path):
    script = tmp_path / "server.py"
    script.write_text(SERVER_SCRIPT, encoding="utf-8")
    target = ProcessHttpTarget(
        project_root=tmp_path,
        command=[sys.executable, "server.py"],
        health_path="/health",
        port=_free_port(),
        startup_timeout_s=30,
        log_dir=tmp_path / "logs",
    )
    try:
        trajectory = target.run(RunRequest(task_id="p1", messages=[{"role": "user", "content": "hello"}]))
        assert trajectory.answer == "echo:hello"
        assert target.capabilities().lifecycle == "managed"
    finally:
        process = target.process
        target.stop()
    assert process is not None
    assert process.poll() is not None
    assert (tmp_path / "logs" / "target.log").exists()


def test_process_http_rejects_unlisted_command(tmp_path: Path):
    import pytest

    with pytest.raises(ValueError):
        ProcessHttpTarget(project_root=tmp_path, command=["curl", "http://example.com"], port=1)
