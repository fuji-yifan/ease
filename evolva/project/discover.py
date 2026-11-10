from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MANIFEST_NAMES = (
    "project.yaml",
    "project.yml",
    "project.json",
    "ease.yaml",
    "ease.yml",
    "agentclinic.yaml",
    "agentclinic.yml",
)

_DENY_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__",
    "dist", "build", "coverage", ".next", ".nuxt", "target", ".idea", ".cache",
}
_TEXT_SUFFIXES = {
    ".py", ".ts", ".js", ".mjs", ".cjs", ".json", ".yaml", ".yml", ".toml",
    ".md", ".txt", ".env", ".cfg", ".ini", ".sh",
}
_KEY_ENVS = (
    "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY", "MOONSHOT_API_KEY",
    "ANTHROPIC_API_KEY", "ZHIPUAI_API_KEY", "GEMINI_API_KEY",
)
_NODE_FRAMEWORK_PORTS = {"next": 3000, "nuxt": 3000, "@nestjs/core": 3000, "express": 3000, "fastify": 3000, "koa": 3000}
_PYTHON_FRAMEWORK_PORT = 8000
_MAX_SCAN_FILES = 400
_MAX_TEXT_BYTES = 128_000


@dataclass
class Discovery:
    """A best-effort manifest derived from a project directory."""

    root: Path
    manifest: dict[str, Any]
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    existing_manifest: Path | None = None

    @property
    def writable(self) -> bool:
        return bool(self.manifest.get("targets"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "manifest": self.manifest,
            "yaml": render_manifest(self.manifest),
            "notes": list(self.notes),
            "warnings": list(self.warnings),
            "existing_manifest": str(self.existing_manifest) if self.existing_manifest else "",
            "writable": self.writable,
        }


def resolve_input_path(value: str | Path) -> Path:
    """Accept Linux/WSL paths and Windows drive paths such as ``D:\\frontend\\app``."""
    text = str(value).strip().strip('"').strip("'")
    if os.name != "nt" and re.match(r"^[A-Za-z]:[\\/]", text):
        converted = _windows_to_posix(text)
        if converted is not None:
            return converted
    return Path(text).expanduser()


def _windows_to_posix(text: str) -> Path | None:
    try:
        proc = subprocess.run(["wslpath", "-u", text], capture_output=True, text=True, timeout=2)
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    drive = text[0].lower()
    rest = text[2:].lstrip("\\/").replace("\\", "/")
    return Path(f"/mnt/{drive}/{rest}") if rest else None


def discover_project(path: str | Path) -> Discovery:
    """Inspect a directory and propose a project manifest without writing anything."""
    target = resolve_input_path(path).resolve()
    if not target.exists():
        raise FileNotFoundError(f"path not found: {target}")
    if target.is_file():
        data = _load_existing(target)
        return Discovery(
            root=target.parent,
            manifest=data,
            notes=[f"使用已有 manifest：{target.name}"],
            existing_manifest=target,
        )
    existing = next((target / name for name in MANIFEST_NAMES if (target / name).is_file()), None)
    if existing is not None:
        return Discovery(
            root=target,
            manifest=_load_existing(existing),
            notes=[f"检测到已有 manifest：{existing.name}，直接使用，不覆盖。"],
            existing_manifest=existing,
        )

    texts = _scan_texts(target)
    project_id = _slug(target.name)
    manifest: dict[str, Any] = {
        "id": project_id,
        "name": target.name,
        "root": str(target),
        "targets": {},
        "safety": {"deny_paths": sorted({".git", ".env", "node_modules", ".venv", "dist", "build"})},
    }
    notes: list[str] = []
    warnings: list[str] = []

    node = _discover_node(target, texts, notes, warnings)
    if node is None:
        node = _discover_python(target, texts, notes, warnings)
    if node is not None:
        manifest["targets"]["managed"] = node

    surfaces = _detect_surfaces(target)
    if surfaces:
        manifest["surfaces"] = surfaces
        notes.append("可读 surface：" + ", ".join(f"{key}={len(items)}" for key, items in surfaces.items()))
    else:
        notes.append("未发现 prompts/skills 约定文件；仍可评测，但只给 guidance，不生成 diff。")

    if not manifest["targets"]:
        warnings.append(
            "未识别到可启动命令（支持 package.json 或 pyproject/requirements 中的 Python 服务）。"
            "请手动编写 manifest，或用 type: http_openai 指向已在运行的服务。"
        )
    return Discovery(root=target, manifest=manifest, notes=notes, warnings=warnings)


def render_manifest(manifest: dict[str, Any]) -> str:
    try:
        import yaml
    except ImportError:  # pragma: no cover - langgraph normally pulls PyYAML
        return json.dumps(manifest, ensure_ascii=False, indent=2)
    return yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False)


def write_manifest(discovery: Discovery, out_path: str | Path) -> Path:
    """Write a discovered manifest to ``out_path`` (never inside the inspected project)."""
    if not discovery.writable:
        raise ValueError("无法自动生成 manifest：" + "；".join(discovery.warnings or discovery.notes))
    destination = Path(out_path).expanduser().resolve()
    root = discovery.root.resolve()
    if destination == root or root in destination.parents:
        raise ValueError(f"refusing to write manifest inside the inspected project: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(render_manifest(discovery.manifest), encoding="utf-8")
    return destination


def default_manifest_path(discovery: Discovery, clinic_home: str | Path) -> Path:
    project_id = _slug(str(discovery.manifest.get("id") or discovery.root.name))
    return Path(clinic_home).expanduser().resolve() / "projects" / project_id / "project.yaml"


# -- discovery internals -------------------------------------------------


def _discover_node(root: Path, texts: dict[str, str], notes: list[str], warnings: list[str]) -> dict[str, Any] | None:
    package_path = root / "package.json"
    if not package_path.is_file():
        return None
    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        warnings.append(f"package.json 无法解析：{exc}")
        return None
    scripts = {str(key): str(value) for key, value in (package.get("scripts") or {}).items()}
    script = next((name for name in ("start:dev", "dev", "start", "serve") if name in scripts), "")
    if not script:
        warnings.append("package.json 中没有 start:dev/dev/start/serve 脚本。")
        return None
    manager = _package_manager(root)
    deps = {**(package.get("dependencies") or {}), **(package.get("devDependencies") or {})}
    port = _detect_port(texts)
    if port is None:
        port = next((value for name, value in _NODE_FRAMEWORK_PORTS.items() if name in deps), 3000)
    health = _detect_health(texts, "node")
    api_key_env, model = _detect_credentials(texts)
    chat_route = _detect_chat_route(texts)
    if not _has_openai_route(texts):
        hint = f"检测到自定义聊天路由 {chat_route}；" if chat_route else ""
        warnings.append(
            hint
            + "未发现 OpenAI 兼容路由（/v1/chat/completions）。可在 project.yaml 用 type: http_json "
            "声明请求/响应映射（支持 SSE），否则评测会失败。"
        )
    if chat_route:
        notes.append(f"自定义聊天路由：{chat_route}（如要评测，可配置 type: http_json）")
    notes.append(f"Node 项目：{manager} run {script}，预计端口 {port}")
    target: dict[str, Any] = {
        "type": "process_http",
        "command": [manager, "run", script],
        "cwd": ".",
        "health_path": health,
        "port": port,
        "startup_timeout_s": 60,
        "env_allowlist": _env_allowlist(api_key_env),
    }
    if model:
        target["model"] = model
    if api_key_env:
        target["api_key_env"] = api_key_env
        notes.append(f"使用环境变量 {api_key_env} 作为模型密钥")
    return target


def _discover_python(root: Path, texts: dict[str, str], notes: list[str], warnings: list[str]) -> dict[str, Any] | None:
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8") if (root / "pyproject.toml").is_file() else ""
    requirements = ""
    for name in ("requirements.txt", "requirements-dev.txt"):
        if (root / name).is_file():
            requirements += (root / name).read_text(encoding="utf-8", errors="ignore")
    stack = f"{pyproject}\n{requirements}".lower()
    if not any(name in stack for name in ("fastapi", "uvicorn", "flask", "starlette")):
        return None
    module = _detect_python_app(root)
    port = _detect_port(texts) or _PYTHON_FRAMEWORK_PORT
    health = _detect_health(texts, "python")
    api_key_env, model = _detect_credentials(texts)
    command = ["python3", "-m", "uvicorn", module, "--host", "127.0.0.1", "--port", str(port)]
    notes.append(f"Python 项目：uvicorn {module}，预计端口 {port}")
    if not _has_openai_route(texts):
        warnings.append("未发现 OpenAI 兼容路由（/v1/chat/completions），评测前请确认目标接口。")
    target: dict[str, Any] = {
        "type": "process_http",
        "command": command,
        "cwd": ".",
        "health_path": health,
        "port": port,
        "startup_timeout_s": 60,
        "env_allowlist": _env_allowlist(api_key_env),
    }
    if model:
        target["model"] = model
    if api_key_env:
        target["api_key_env"] = api_key_env
        notes.append(f"使用环境变量 {api_key_env} 作为模型密钥")
    return target


def _detect_python_app(root: Path) -> str:
    for path in sorted(root.rglob("*.py")):
        if any(part in _DENY_DIRS for part in path.relative_to(root).parts):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        match = re.search(r"^(\w+)\s*=\s*(?:FastAPI|Flask)\s*\(", text, re.MULTILINE)
        if match:
            module = path.relative_to(root).with_suffix("").as_posix().replace("/", ".")
            return f"{module}:{match.group(1)}"
    return "main:app"


def _detect_surfaces(root: Path) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {"prompt": [], "skills": [], "config": []}
    for path in sorted(root.rglob("*")):
        if len(groups["prompt"]) + len(groups["skills"]) + len(groups["config"]) >= 60:
            break
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in _DENY_DIRS for part in rel.parts) or path.suffix.lower() not in _TEXT_SUFFIXES:
            continue
        name = path.name.lower()
        parts = [part.lower() for part in rel.parts]
        if "skill" in name or "skills" in parts:
            groups["skills"].append(rel.as_posix())
        elif "prompt" in name or "prompts" in parts or name in {"system.md", "system.txt"}:
            groups["prompt"].append(rel.as_posix())
        elif name in {"agent.config.json", "agent.config.ts", "agent.config.yaml", "agent.config.yml"}:
            groups["config"].append(rel.as_posix())
    return {key: items for key, items in groups.items() if items}


def _scan_texts(root: Path) -> dict[str, str]:
    texts: dict[str, str] = {}
    for current, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name not in _DENY_DIRS]
        for name in files:
            path = Path(current) / name
            suffix = path.suffix.lower()
            if suffix not in _TEXT_SUFFIXES and not name.startswith(".env"):
                continue
            try:
                if path.stat().st_size > _MAX_TEXT_BYTES:
                    continue
                texts[path.relative_to(root).as_posix()] = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if len(texts) >= _MAX_SCAN_FILES:
                return texts
    return texts


def _detect_port(texts: dict[str, str]) -> int | None:
    pattern = re.compile(
        r"(?:process\.env\.PORT[^0-9]{0,20}|PORT\s*[:=]\s*['\"]?|\bport\s*[:=]\s*['\"]?|--port\s+)(\d{2,5})",
        re.IGNORECASE,
    )
    for name, text in texts.items():
        if name.endswith((".md", ".txt")) and "port" not in text.lower():
            continue
        match = pattern.search(text)
        if match:
            value = int(match.group(1))
            if 1 <= value <= 65535:
                return value
    return None


def _detect_health(texts: dict[str, str], runtime: str = "") -> str:
    pattern = re.compile(r"['\"`](/(?:health|healthz|ready|live)[a-z/_-]*)['\"`]", re.IGNORECASE)
    matches: list[tuple[str, str]] = []
    for name, text in texts.items():
        for match in pattern.finditer(text):
            matches.append((name, match.group(1)))
    preferred = {"node": (".ts", ".js", ".mjs", ".cjs"), "python": (".py",)}.get(runtime, ())
    for name, path in matches:
        if preferred and name.lower().endswith(preferred):
            return path
    # NestJS-style relative routes: @Controller('agent') + @Get('healthz') + setGlobalPrefix('api/v1')
    route = re.compile(r"@Get\(\s*['\"]([^'\"]*(?:health|healthz|ready|live)[^'\"]*)['\"]\s*\)", re.IGNORECASE)
    controller = re.compile(r"@Controller\(\s*['\"]([^'\"]*)['\"]")
    prefix_pattern = re.compile(r"setGlobalPrefix\(\s*['\"]([^'\"]*)['\"]")
    for text in texts.values():
        match = route.search(text)
        if not match:
            continue
        segments = []
        prefix = next((m.group(1) for m in (prefix_pattern.search(other) for other in texts.values()) if m), "")
        if prefix:
            segments.append(prefix)
        ctrl = controller.search(text)
        if ctrl and ctrl.group(1):
            segments.append(ctrl.group(1))
        segments.append(match.group(1))
        return "/" + "/".join(part.strip("/") for part in segments if part.strip("/"))
    if matches:
        return matches[0][1]
    return "/health"


def _detect_chat_route(texts: dict[str, str]) -> str:
    express = re.compile(r"app\.(?:post|put)\(\s*['\"](/[^'\"]*(?:chat|messages?)[^'\"]*)['\"]", re.IGNORECASE)
    for text in texts.values():
        match = express.search(text)
        if match:
            return match.group(1)
    route = re.compile(r"@Post\(\s*['\"]([^'\"]*(?:chat|messages?)[^'\"]*)['\"]\s*\)", re.IGNORECASE)
    controller = re.compile(r"@Controller\(\s*['\"]([^'\"]*)['\"]")
    prefix_pattern = re.compile(r"setGlobalPrefix\(\s*['\"]([^'\"]*)['\"]")
    best = ""
    for text in texts.values():
        for match in route.finditer(text):
            segments = []
            prefix = next((m.group(1) for m in (prefix_pattern.search(other) for other in texts.values()) if m), "")
            if prefix:
                segments.append(prefix)
            ctrl = controller.search(text)
            if ctrl and ctrl.group(1):
                segments.append(ctrl.group(1))
            segments.append(match.group(1))
            path = "/" + "/".join(part.strip("/") for part in segments if part.strip("/"))
            if not best or match.group(1).strip("/") == "chat":
                best = path
    return best


def _has_openai_route(texts: dict[str, str]) -> bool:
    pattern = re.compile(r"(chat/completions|/v1/chat|openai)", re.IGNORECASE)
    return any(pattern.search(text) for text in texts.values())


def _detect_credentials(texts: dict[str, str]) -> tuple[str, str]:
    joined = "\n".join(texts.values())
    api_key_env = next((name for name in _KEY_ENVS if name in joined), "")
    model = ""
    match = re.search(r"^(?:OPENAI_MODEL|DEEPSEEK_MODEL|MODEL)\s*=\s*([A-Za-z0-9._:/-]+)", joined, re.MULTILINE)
    if match:
        model = match.group(1).strip()
    return api_key_env, model


def _env_allowlist(api_key_env: str) -> list[str]:
    allow = ["PATH", "HOME", "NODE_ENV", "PORT"]
    if api_key_env:
        allow.append(api_key_env)
    return list(dict.fromkeys(allow))


def _package_manager(root: Path) -> str:
    if (root / "pnpm-lock.yaml").is_file():
        return "pnpm"
    if (root / "yarn.lock").is_file():
        return "yarn"
    return "npm"


def _load_existing(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        import yaml

        data = yaml.safe_load(text)
    else:
        data = json.loads(text)
    return dict(data or {})


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    if cleaned:
        return cleaned
    # 中文/非 ASCII 目录名：用哈希后缀保证不同项目不会都叫 "project"
    return f"project-{hashlib.sha1(value.encode('utf-8')).hexdigest()[:8]}"
