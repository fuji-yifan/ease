from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from evolva.project.manifest import ProjectSpec, TargetSpec

_TYPE_ALIASES = {
    "http_openai": "http_openai",
    "openai": "http_openai",
    "http": "http_openai",
    "http_json": "http_json",
    "http-custom": "http_json",
    "json_http": "http_json",
    "rest": "http_json",
    "process_http": "process_http",
    "process": "process_http",
    "evolva_native": "evolva_native",
    "native": "evolva_native",
    "builtin": "evolva_native",
    "mcp": "mcp",
    "mcp_stdio": "mcp",
    "mcp-stdio": "mcp",
}
SUPPORTED_TYPES = ("http_openai", "http_json", "process_http", "evolva_native", "mcp")
_TARGET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class TargetValidationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def normalize_target_type(raw: str) -> str:
    kind = _TYPE_ALIASES.get(str(raw or "").strip().lower())
    if kind is None:
        raise TargetValidationError(
            "INVALID_TARGET_TYPE",
            f"unsupported target type: {raw}; supported: {', '.join(SUPPORTED_TYPES)}",
        )
    return kind


def lifecycle_for(type_: str) -> str:
    # Both spawn a local process for the duration of the run, so EASE owns them.
    return "managed" if normalize_target_type(type_) in {"process_http", "mcp"} else "external"


def validate_target(*, name: str, type_: str, config: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    clean_name = str(name or "").strip()
    if not _TARGET_NAME.match(clean_name):
        raise TargetValidationError(
            "INVALID_TARGET_NAME",
            "target name must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}",
        )
    kind = normalize_target_type(type_)
    if not isinstance(config, dict):
        raise TargetValidationError("INVALID_TARGET_CONFIG", "target config must be an object")
    if "api_key" in config:
        raise TargetValidationError(
            "SECRET_NOT_ALLOWED",
            "inline api_key is not stored; use api_key_env and set the secret in the server environment",
        )
    clean = dict(config)

    if kind in {"http_openai", "http_json"}:
        base_url = str(clean.get("base_url") or "").strip()
        if not base_url:
            raise TargetValidationError("INVALID_TARGET_CONFIG", f"{kind} target requires base_url")
        if not base_url.startswith(("http://", "https://")):
            raise TargetValidationError("INVALID_TARGET_CONFIG", "base_url must start with http:// or https://")
        clean["base_url"] = base_url

    if kind == "http_json":
        request = clean.get("request")
        if request is not None and not isinstance(request, dict):
            raise TargetValidationError("INVALID_TARGET_CONFIG", "request must be an object")
        response = clean.get("response")
        if response is not None and not isinstance(response, dict):
            raise TargetValidationError("INVALID_TARGET_CONFIG", "response must be an object")

    if kind == "process_http":
        command = clean.get("command")
        if not isinstance(command, list) or not command or not all(isinstance(item, str) and item for item in command):
            raise TargetValidationError(
                "INVALID_TARGET_CONFIG", "process_http target requires a non-empty command list"
            )
        port = clean.get("port", 3000)
        try:
            port = int(port)
        except (TypeError, ValueError) as exc:
            raise TargetValidationError("INVALID_TARGET_CONFIG", "port must be an integer") from exc
        if port < 1 or port > 65535:
            raise TargetValidationError("INVALID_TARGET_CONFIG", "port must be between 1 and 65535")
        clean["port"] = port
        if "cwd" in clean and not isinstance(clean["cwd"], str):
            raise TargetValidationError("INVALID_TARGET_CONFIG", "cwd must be a string")

    if kind == "mcp":
        command = clean.get("command")
        if not isinstance(command, list) or not command or not all(isinstance(item, str) and item for item in command):
            raise TargetValidationError("INVALID_TARGET_CONFIG", "mcp target requires a non-empty command list")
        if "cwd" in clean and not isinstance(clean["cwd"], str):
            raise TargetValidationError("INVALID_TARGET_CONFIG", "cwd must be a string")
        if "env" in clean and not isinstance(clean["env"], dict):
            raise TargetValidationError("INVALID_TARGET_CONFIG", "env must be an object")
        for key in ("tool", "arg_name"):
            if key in clean and not isinstance(clean[key], str):
                raise TargetValidationError("INVALID_TARGET_CONFIG", f"{key} must be a string")

    for key in ("timeout_s", "startup_timeout_s", "max_retries"):
        if key in clean:
            try:
                clean[key] = int(clean[key])
            except (TypeError, ValueError) as exc:
                raise TargetValidationError("INVALID_TARGET_CONFIG", f"{key} must be an integer") from exc

    return clean_name, kind, clean


def spec_with_store_targets(store: Any, project: dict[str, Any]) -> ProjectSpec:
    """Load the manifest and overlay registered targets so online edits take effect."""
    spec = ProjectSpec.from_file(project["manifest_path"])
    for row in store.list_targets(str(project["id"])):
        name = str(row["name"])
        config = dict(row.get("config") or {})
        if not config and name in spec.targets:
            # Registrations that only mirror the manifest (empty config) must not blank out
            # the manifest's target settings.
            continue
        spec.targets[name] = TargetSpec(name=name, type=str(row["type"]), config=config)
    return spec


def health_url_for(target: dict[str, Any]) -> str | None:
    kind = _TYPE_ALIASES.get(str(target.get("type") or "").lower(), str(target.get("type") or "").lower())
    if kind == "evolva_native":
        return None
    config = dict(target.get("config") or {})
    base_url = str(config.get("base_url") or "").rstrip("/")
    if not base_url:
        return None
    path = str(config.get("health_path") or "").strip()
    if kind in {"http_json", "process_http"} and not path:
        path = "/health"
    if not path:
        return base_url
    return base_url + (path if path.startswith("/") else "/" + path)


def probe_health(target: dict[str, Any]) -> dict[str, Any]:
    url = health_url_for(target)
    if url is None:
        return {"healthy": True, "detail": "local target", "url": ""}
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return {"healthy": True, "detail": f"HTTP {response.status}", "url": url}
    except urllib.error.HTTPError as exc:
        return {"healthy": True, "detail": f"HTTP {exc.code}", "url": url}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        if getattr(reason, "errno", None) == 111:
            detail = "连接被拒绝，服务可能未启动"
        elif isinstance(reason, TimeoutError):
            detail = "连接超时"
        else:
            detail = f"连接失败（{reason}）"
        return {"healthy": False, "detail": detail, "url": url}


def preflight_target(target: dict[str, Any]) -> None:
    """Reject a run early with an actionable message instead of failing task 1.

    Managed targets auto-start inside the adapter, so only external HTTP targets
    need a reachability probe. Credentials are checked for every HTTP target:
    a missing or expired bearer token is the most common first-run failure.
    """
    kind = _TYPE_ALIASES.get(str(target.get("type") or "").lower(), str(target.get("type") or "").lower())
    config = dict(target.get("config") or {})
    api_key_env = str(config.get("api_key_env") or "").strip()
    if api_key_env and kind in {"http_openai", "http_json", "process_http"}:
        token = os.environ.get(api_key_env, "").strip()
        if not token:
            raise TargetValidationError(
                "TARGET_AUTH_MISSING",
                f"接入目标需要凭据，但环境变量 {api_key_env} 未设置；"
                f"请把 token 写入 ~/.ease/env 后重启后端",
            )
        expires_at = _jwt_expires_at(token)
        if expires_at is not None and expires_at <= time.time():
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(expires_at))
            raise TargetValidationError(
                "TARGET_AUTH_EXPIRED",
                f"接入目标的凭据（{api_key_env}）已于 {when} 过期；"
                f"请更新 ~/.ease/env 中的 {api_key_env} 并重启后端后重试",
            )
    if target.get("lifecycle") == "managed" or kind in {"evolva_native", "process_http"}:
        return
    health = probe_health(target)
    if not health.get("healthy"):
        url = str(health.get("url") or "").strip()
        detail = str(health.get("detail") or "连接失败")
        raise TargetValidationError(
            "TARGET_UNREACHABLE",
            f"接入目标不可达（{url or '未配置 base_url'}）：{detail}。"
            f"请先启动该服务，或到项目页把接入方式改为托管启动",
        )


def _jwt_expires_at(token: str) -> float | None:
    """Read `exp` from a JWT without verifying it (advisory preflight only)."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode("utf-8")).decode("utf-8"))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return float(data.get("exp"))
    except (TypeError, ValueError):
        return None


class TargetSupervisor:
    """Keep managed target processes alive between menu actions."""

    def __init__(self, store: Any, clinic_home: str | Path):
        self.store = store
        self.clinic_home = Path(clinic_home).expanduser().resolve()
        self._adapters: dict[str, Any] = {}
        self._lock = threading.Lock()

    def has(self, target_id: str) -> bool:
        with self._lock:
            return target_id in self._adapters

    def up(self, project: dict[str, Any], target: dict[str, Any]) -> Any:
        if target.get("lifecycle") != "managed":
            raise TargetValidationError("TARGET_NOT_MANAGED", "external targets are started outside EASE")
        target_id = str(target["id"])
        with self._lock:
            adapter = self._adapters.get(target_id)
            if adapter is not None and adapter.health():
                self.store.set_target_status(target_id, "running")
                return adapter
            if adapter is not None:
                adapter.close()
                self._adapters.pop(target_id, None)
            spec = spec_with_store_targets(self.store, project)
            built = spec.build_target(str(target["name"]))
            log_dir = self.clinic_home / "projects" / str(project["id"]) / "targets" / target_id
            if hasattr(built, "log_dir"):
                built.log_dir = log_dir
            try:
                built.start()
            except Exception as exc:  # noqa: BLE001 - surfaced as a failed lifecycle action
                self.store.set_target_status(target_id, "error")
                raise TargetValidationError("TARGET_START_FAILED", str(exc)) from exc
            self._adapters[target_id] = built
            self.store.set_target_status(target_id, "running")
            return built

    def down(self, target_id: str) -> None:
        with self._lock:
            adapter = self._adapters.pop(target_id, None)
        if adapter is not None:
            adapter.close()
        self.store.set_target_status(target_id, "stopped")

    def stop_all(self) -> None:
        with self._lock:
            adapters = list(self._adapters.values())
            self._adapters.clear()
        for adapter in adapters:
            try:
                adapter.close()
            except Exception:  # noqa: BLE001 - shutdown must not fail
                pass

    def health(self, target: dict[str, Any]) -> dict[str, Any]:
        target_id = str(target["id"])
        with self._lock:
            adapter = self._adapters.get(target_id)
        if adapter is not None:
            healthy = bool(adapter.health())
            return {"healthy": healthy, "detail": "managed process", "url": ""}
        if target.get("lifecycle") == "managed":
            return {"healthy": False, "detail": "managed target is not running", "url": ""}
        return probe_health(target)
