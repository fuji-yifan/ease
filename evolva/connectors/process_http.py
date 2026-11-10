from __future__ import annotations

import os
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from evolva.compat import env_compat
from evolva.connectors.base import Capabilities, Capability, RunRequest, TargetAdapter, Trajectory
from evolva.connectors.http_json import JsonHttpTarget
from evolva.connectors.http_openai import OpenAIHttpTarget, TargetRequestError

DEFAULT_ALLOWED_COMMANDS = {
    "python",
    "python3",
    "node",
    "npm",
    "npx",
    "pnpm",
    "yarn",
    "bun",
    "uvicorn",
    "gunicorn",
    "poetry",
    "go",
    "cargo",
    "java",
    "mvn",
    "gradle",
    "dotnet",
}


class ProcessHttpTarget(TargetAdapter):
    """Start a local process, wait for its HTTP endpoint, then evaluate it."""

    kind = "process_http"

    def __init__(
        self,
        *,
        project_root: Path,
        command: list[str],
        cwd: str = ".",
        health_path: str = "/health",
        port: int = 3000,
        startup_timeout_s: int = 60,
        env_allowlist: list[str] | None = None,
        base_url: str = "",
        base_path: str = "",
        protocol: str = "",
        request_spec: dict[str, Any] | None = None,
        model: str = "",
        api_key_env: str = "",
        timeout_s: int = 120,
        log_dir: Path | None = None,
        scenario_aliases: dict[str, str] | None = None,
    ):
        if not command:
            raise ValueError("process target requires a command list")
        self.project_root = project_root.resolve()
        self.cwd = _resolve_cwd(self.project_root, cwd)
        self.command = [str(item) for item in command]
        _validate_command(self.command, self.project_root)
        self.health_path = health_path if health_path.startswith("/") else "/" + health_path
        self.requested_port = int(port)
        self.port = int(port)
        self.startup_timeout_s = int(startup_timeout_s)
        self.env_allowlist = list(env_allowlist or [])
        self.model = model
        self.timeout_s = timeout_s
        self.log_dir = log_dir
        self.base_path = base_path.rstrip("/")
        self.protocol = (protocol or "openai").strip().lower()
        self.request_spec = request_spec
        self.process: subprocess.Popen[bytes] | None = None
        self._log_handle: Any = None
        if self.protocol in {"http_json", "json"}:
            self._client: TargetAdapter = JsonHttpTarget(
                f"http://127.0.0.1:{self.port}{self.base_path}",
                spec=request_spec,
                model=model,
                api_key_env=api_key_env,
                timeout_s=timeout_s,
                scenario_aliases=scenario_aliases,
            )
        else:
            self._client = OpenAIHttpTarget(
                base_url or f"http://127.0.0.1:{self.port}/v1",
                model=model,
                api_key_env=api_key_env,
                timeout_s=timeout_s,
            )

    def capabilities(self) -> Capabilities:
        protocol = "http_json" if self.protocol in {"http_json", "json"} else "openai_chat"
        caps = set(self._client.capabilities().caps) | {Capability.RUN}
        return Capabilities(caps=frozenset(caps), lifecycle="managed", protocol=protocol, version="1")

    def start(self) -> None:
        if self.process is not None and self.process.poll() is None:
            return
        self.port = _free_port(self.requested_port, self.requested_port + 20)
        if self.protocol in {"http_json", "json"}:
            self._client.base_url = f"http://127.0.0.1:{self.port}{self.base_path}"
        else:
            self._client.base_url = f"http://127.0.0.1:{self.port}/v1"
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""), "PORT": str(self.port)}
        if self.model:
            env["MODEL"] = self.model
        for key in self.env_allowlist:
            if key in os.environ:
                env[key] = os.environ[key]
        self._log_handle = self._open_log()
        self.process = subprocess.Popen(
            self.command,
            cwd=self.cwd,
            env={key: value for key, value in env.items() if value != ""},
            stdout=self._log_handle or subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self._wait_until_ready()

    def run(self, request: RunRequest) -> Trajectory:
        self.start()
        return self._client.run(request)

    def health(self) -> bool:
        if self.process is not None and self.process.poll() is not None:
            return False
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{self.port}{self.health_path}", timeout=3)
            return True
        except urllib.error.HTTPError:
            return True  # the server answered, even if the path is protected or missing
        except (urllib.error.URLError, TimeoutError, OSError):
            return False

    def stop(self) -> None:
        process = self.process
        self.process = None
        if process is not None and process.poll() is None:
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
            except Exception:
                pass
            self._log_handle = None

    def _wait_until_ready(self) -> None:
        deadline = time.time() + self.startup_timeout_s
        while time.time() < deadline:
            if self.process is not None and self.process.poll() is not None:
                raise TargetRequestError(f"target process exited early with code {self.process.returncode}: {self._log_tail()}")
            if self.health():
                return
            time.sleep(0.5)
        self.stop()
        raise TargetRequestError(f"target did not become healthy within {self.startup_timeout_s}s: {self._log_tail()}")

    def _open_log(self) -> Any:
        if self.log_dir is None:
            return None
        self.log_dir.mkdir(parents=True, exist_ok=True)
        return (self.log_dir / "target.log").open("ab")

    def _log_tail(self, limit: int = 2000) -> str:
        if self.log_dir is None:
            return ""
        path = self.log_dir / "target.log"
        if not path.exists():
            return ""
        try:
            return path.read_bytes()[-limit:].decode("utf-8", errors="replace")
        except OSError:
            return ""


def _resolve_cwd(root: Path, cwd: str) -> Path:
    path = (root / cwd).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"process cwd escapes project root: {cwd}") from exc
    return path


def _validate_command(command: list[str], root: Path) -> None:
    executable = command[0]
    if any(sep in executable for sep in (";", "&&", "||", "|", "`", "$")):
        raise ValueError(f"unsafe target command: {executable}")
    name = Path(executable).name
    allowed = {
        item.strip()
        for item in (env_compat("EASE_ALLOWED_COMMANDS", "AGENTCLINIC_ALLOWED_COMMANDS", "") or "").split(",")
        if item.strip()
    }
    allowed = allowed or DEFAULT_ALLOWED_COMMANDS
    if name in allowed:
        return
    candidate = (root / executable).resolve()
    if candidate.exists() and root in candidate.parents:
        return
    raise ValueError(f"target command not allowed: {executable}")


def _free_port(start: int, end: int) -> int:
    for port in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise TargetRequestError(f"no free port in range {start}-{end}")
