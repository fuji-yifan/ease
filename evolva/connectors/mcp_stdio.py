from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from evolva.connectors.base import Capabilities, Capability, RunRequest, TargetAdapter, Trajectory
from evolva.connectors.http_openai import TargetRequestError
from evolva.connectors.process_http import _validate_command

# Keep to the pre-2025-06-18 revision so requests after initialize do not need
# to carry a contextId. Servers negotiate down to what we offer.
_MCP_PROTOCOL_VERSION = "2025-03-26"


class MCPStdioTarget(TargetAdapter):
    """A minimal MCP stdio client used to evaluate a Model Context Protocol server.

    The model under evaluation is any tool on the MCP server. The run prompt is
    passed into that tool's first string parameter (or the configured `arg_name`),
    and the answer is the concatenated text content of the tool result.

    ``run`` lazily spawns the server and keeps it alive across tasks; ``close``
    sends ``shutdown`` and then reclaims the whole process group.
    """

    kind = "mcp"

    def __init__(
        self,
        *,
        command: list[str],
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        tool: str = "chat",
        arg_name: str = "",
        timeout_s: int = 120,
        startup_timeout_s: int = 60,
        log_dir: Path | None = None,
    ):
        if not command:
            raise ValueError("mcp target requires a command list")
        root = Path(cwd or ".").expanduser().resolve()
        _validate_command([str(item) for item in command], root)
        self.command = [str(item) for item in command]
        self.cwd = str(cwd) if cwd else None
        self.env = dict(env or {})
        self.tool = str(tool or "chat")
        self.arg_name = str(arg_name or "")  # empty → resolved from the tool schema
        self.timeout_s = int(timeout_s or 120)
        self.startup_timeout_s = int(startup_timeout_s or 60)
        self.log_dir = Path(log_dir) if log_dir else None
        self.process: subprocess.Popen[bytes] | None = None
        self._stdin: Any = None
        self._server_info: dict[str, Any] = {}
        self._tools: list[dict[str, Any]] = []
        self._inflight: dict[int, dict[str, Any] | None] = {}
        self._cond = threading.Condition()
        self._id_lock = threading.Lock()
        self._id_seq = 0
        self._reader: threading.Thread | None = None
        self._log_handle: Any = None

    # -- lifecycle ---------------------------------------------------------

    def capabilities(self) -> Capabilities:
        return Capabilities(
            caps=frozenset({Capability.RUN}),
            lifecycle="managed",
            protocol="mcp",
            version="1",
        )

    def start(self) -> None:
        """Spawn the server process and negotiate the MCP handshake."""
        if self.process is not None and self.process.poll() is None:
            return
        self._log_handle = self._open_log()
        env = {key: value for key, value in self.env.items() if value != ""}
        self.process = subprocess.Popen(
            self.command,
            cwd=self.cwd,
            env={**os.environ, **env} if env else os.environ,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._log_handle or subprocess.DEVNULL,
            start_new_session=True,
        )
        self._stdin = self.process.stdin
        self._reader = threading.Thread(
            target=self._read_loop,
            args=(self.process.stdout,),
            daemon=True,
            name="ease-mcp-reader",
        )
        self._reader.start()
        try:
            self._initialize()
        except Exception:
            self.close()
            raise

    def _initialize(self) -> None:
        deadline = time.monotonic() + self.startup_timeout_s
        result = self._request(
            "initialize",
            {
                "protocolVersion": _MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "ease", "version": "1"},
            },
            timeout=self.startup_timeout_s,
            deadline=deadline,
        )
        self._server_info = dict(result or {})
        self._send_notification("notifications/initialized")
        tools_result = self._request(
            "tools/list", {}, timeout=self.startup_timeout_s, deadline=deadline
        )
        self._tools = list((tools_result or {}).get("tools") or [])
        if not self.arg_name:
            self.arg_name = self._resolve_arg_name() or "prompt"

    def _resolve_arg_name(self) -> str:
        for tool in self._tools:
            if tool.get("name") != self.tool:
                continue
            schema = tool.get("inputSchema") or {}
            for pname, pspec in (schema.get("properties") or {}).items():
                if isinstance(pspec, dict) and pspec.get("type") == "string":
                    return pname
        return ""

    def health(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def run(self, request: RunRequest) -> Trajectory:
        self.start()
        available = sorted(str(tool.get("name") or "") for tool in self._tools)
        if self.tool not in available:
            raise TargetRequestError(
                f"MCP server 上没有工具 {self.tool!r}（可用：{', '.join(available) or '无'}）",
                code="MCP_TOOL_NOT_FOUND",
                hint="在目标配置里把 tool 改成实际存在的工具名，或先到 MCP 客户端执行 tools/list 确认",
            )
        started = time.monotonic()
        arguments = {self.arg_name: request.prompt}
        result = self._request(
            "tools/call",
            {"name": self.tool, "arguments": arguments},
            timeout=request.timeout_s or self.timeout_s,
        )
        traj = Trajectory(raw=dict(result or {}))
        traj.answer = self._extract_text(result)
        traj.latency_ms = int((time.monotonic() - started) * 1000)
        traj.tool_calls.append({"tool": self.tool, "arguments": dict(arguments)})
        if isinstance(result, dict) and result.get("isError"):
            traj.tool_logs.append(f"MCP tool {self.tool} returned isError=true: {traj.answer[:200]}")
        return traj

    @staticmethod
    def _extract_text(result: Any) -> str:
        if not isinstance(result, dict):
            return ""
        parts: list[str] = []
        for item in result.get("content") or []:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)

    def stop(self) -> None:
        process, self.process = self.process, None
        stdin, self._stdin = self._stdin, None
        if process is not None and process.poll() is None:
            if stdin is not None:
                try:
                    payload = json.dumps(
                        {"jsonrpc": "2.0", "method": "shutdown", "id": self._next_id()},
                        separators=(",", ":"),
                    ) + "\n"
                    stdin.write(payload.encode("utf-8"))
                    stdin.flush()
                    process.wait(timeout=2)
                except Exception:  # noqa: BLE001 - shutdown is best effort
                    pass
                try:
                    stdin.close()
                except Exception:  # noqa: BLE001
                    pass
            if process.poll() is None:
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        process.kill()
                    process.wait(timeout=5)
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except Exception:  # noqa: BLE001
                pass
            self._log_handle = None

    def close(self) -> None:
        self.stop()

    # -- JSON-RPC plumbing -------------------------------------------------

    def _next_id(self) -> int:
        with self._id_lock:
            self._id_seq += 1
            return self._id_seq

    def _send(self, payload: dict[str, Any]) -> None:
        if self._stdin is None:
            raise TargetRequestError("MCP 子进程已退出，无法写入", code="MCP_PROCESS_DIED")
        try:
            self._stdin.write(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
            )
            self._stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise TargetRequestError("MCP 子进程已退出，无法写入", code="MCP_PROCESS_DIED") from exc

    def _send_notification(self, method: str) -> None:
        self._send({"jsonrpc": "2.0", "method": method})

    def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: int | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any] | None:
        limit = time.monotonic() + (timeout or self.timeout_s)
        req_id = self._next_id()
        self._inflight[req_id] = None
        try:
            self._send({"jsonrpc": "2.0", "method": method, "params": params, "id": req_id})
        except TargetRequestError:
            self._inflight.pop(req_id, None)
            raise
        if deadline is not None:
            limit = min(limit, deadline)
        try:
            with self._cond:
                while True:
                    entry = self._inflight.get(req_id)
                    if entry is not None:
                        if "error" in entry:
                            err = entry.get("error") or {}
                            raise TargetRequestError(
                                f"MCP {method} 失败：{err.get('message', '未知错误')}（code {err.get('code', '?')}）",
                                code="MCP_ERROR",
                            )
                        return entry.get("result")
                    if self.process is None or self.process.poll() is not None:
                        raise TargetRequestError(
                            f"MCP 子进程在等待 {method} 响应时退出", code="MCP_PROCESS_DIED"
                        )
                    remaining = limit - time.monotonic()
                    if remaining <= 0:
                        raise TargetRequestError(
                            f"MCP {method} 在 {timeout or self.timeout_s}s 内无响应", code="MCP_TIMEOUT"
                        )
                    self._cond.wait(min(0.2, remaining))
        finally:
            self._inflight.pop(req_id, None)

    def _dispatch(self, obj: dict[str, Any]) -> None:
        req_id = obj.get("id")
        if isinstance(req_id, int) and req_id in self._inflight:
            with self._cond:
                self._inflight[req_id] = obj
                self._cond.notify_all()

    def _read_loop(self, stdout: Any) -> None:
        buf = bytearray()
        try:
            while True:
                # read1 returns only what is currently buffered/available instead of
                # blocking until the buffer fills (BufferedReader.read(n) blocks on a
                # pipe until n bytes or EOF, so a live server that answers each line
                # would starve the reader and every request would time out).
                chunk = stdout.read1(65536)
                if not chunk:
                    break
                buf += chunk
                consumed = 0
                while True:
                    index = buf.find(b"\n", consumed)
                    if index < 0:
                        break
                    line = bytes(buf[consumed:index]).strip()
                    consumed = index + 1
                    if not line:
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8"))
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        self._dispatch(obj)
                del buf[:consumed]
            if buf.strip():
                try:
                    obj = json.loads(bytes(buf).decode("utf-8"))
                    if isinstance(obj, dict):
                        self._dispatch(obj)
                except ValueError:
                    pass
        except Exception:  # noqa: BLE001 - EOF / closed pipe ends the reader
            pass
        with self._cond:
            self._cond.notify_all()

    # -- log plumbing ------------------------------------------------------

    def _open_log(self) -> Any:
        if self.log_dir is None:
            return None
        self.log_dir.mkdir(parents=True, exist_ok=True)
        return (self.log_dir / "mcp.log").open("ab")

    def _log_tail(self, limit: int = 2000) -> str:
        if self.log_dir is None:
            return ""
        path = self.log_dir / "mcp.log"
        if not path.exists():
            return ""
        try:
            return path.read_bytes()[-limit:].decode("utf-8", errors="replace")
        except OSError:
            return ""