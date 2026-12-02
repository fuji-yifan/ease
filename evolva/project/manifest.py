from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evolva.config import AgentConfig
from evolva.connectors.base import TargetAdapter
from evolva.connectors.evolva_native import EvolvaTargetAdapter
from evolva.connectors.http_json import JsonHttpTarget
from evolva.connectors.http_openai import OpenAIHttpTarget

_MANIFEST_NAMES = (
    "project.yaml",
    "project.yml",
    "project.json",
    "ease.yaml",
    "ease.yml",
    "agentclinic.yaml",
    "agentclinic.yml",
)


@dataclass
class TargetSpec:
    name: str
    type: str
    config: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProjectSpec:
    """Read-only description of an agent project under inspection."""

    id: str
    name: str
    root: Path
    targets: dict[str, TargetSpec] = field(default_factory=dict)
    surfaces: dict[str, list[str]] = field(default_factory=dict)
    safety: dict[str, Any] = field(default_factory=dict)
    scenario_aliases: dict[str, str] = field(default_factory=dict)
    advisor: dict[str, Any] = field(default_factory=dict)
    verification: dict[str, Any] = field(default_factory=dict)
    scorer_plugins: list[str] = field(default_factory=list)
    capabilities: dict[str, Any] = field(default_factory=dict)
    manifest_path: Path | None = None

    @classmethod
    def from_file(cls, path: str | Path) -> "ProjectSpec":
        manifest_path = Path(path).expanduser().resolve()
        if not manifest_path.exists():
            raise FileNotFoundError(f"project manifest not found: {manifest_path}")
        data = _load_manifest(manifest_path)
        if not isinstance(data, dict):
            raise ValueError(f"project manifest must be an object: {manifest_path}")
        project_id = str(data.get("id") or manifest_path.parent.name)
        root = Path(str(data.get("root") or manifest_path.parent)).expanduser()
        if not root.is_absolute():
            root = (manifest_path.parent / root).resolve()
        else:
            root = root.resolve()
        if not root.exists():
            raise FileNotFoundError(f"project root not found: {root}")
        targets: dict[str, TargetSpec] = {}
        for name, spec in dict(data.get("targets") or {}).items():
            if not isinstance(spec, dict):
                raise ValueError(f"target {name} must be an object")
            target_type = str(spec.get("type") or "").strip()
            if not target_type:
                raise ValueError(f"target {name} is missing type")
            options = {key: value for key, value in spec.items() if key != "type"}
            targets[str(name)] = TargetSpec(name=str(name), type=target_type, config=options)
        surfaces = {
            str(key): [str(item) for item in value]
            for key, value in dict(data.get("surfaces") or {}).items()
            if isinstance(value, list)
        }
        safety = dict(data.get("safety") or {})
        scenario_aliases = {
            str(key): str(value)
            for key, value in dict(data.get("scenario_aliases") or {}).items()
            if str(key).strip() and str(value).strip()
        }
        raw_plugins = data.get("scorer_plugins") or []
        if not isinstance(raw_plugins, list):
            raise ValueError("scorer_plugins must be a list of .py paths inside the project root")
        scorer_plugins = [str(item).strip() for item in raw_plugins if str(item).strip()]
        capabilities = data.get("capabilities") or {}
        if not isinstance(capabilities, dict):
            raise ValueError("capabilities must be an object with agents/axes/session")
        spec = cls(
            id=project_id,
            name=str(data.get("name") or project_id),
            root=root,
            targets=targets,
            surfaces=surfaces,
            safety=safety,
            scenario_aliases=scenario_aliases,
            advisor=dict(data.get("advisor") or {}),
            verification=dict(data.get("verification") or {}),
            scorer_plugins=scorer_plugins,
            capabilities=capabilities,
            manifest_path=manifest_path,
        )
        spec.validate()
        return spec

    @classmethod
    def find(cls, start: str | Path) -> "ProjectSpec":
        current = Path(start).expanduser().resolve()
        if current.is_file():
            return cls.from_file(current)
        for directory in [current, *current.parents]:
            for name in _MANIFEST_NAMES:
                candidate = directory / name
                if candidate.exists():
                    return cls.from_file(candidate)
        raise FileNotFoundError(f"no project manifest found from {current}")

    def validate(self) -> None:
        if not self.targets:
            raise ValueError(f"project {self.id} declares no targets")
        for key, patterns in self.surfaces.items():
            for pattern in patterns:
                rel = Path(pattern)
                if rel.is_absolute() or ".." in rel.parts:
                    raise ValueError(f"surface {key} pattern escapes project root: {pattern}")
        deny = {str(item) for item in self.safety.get("deny_paths", [])}
        if ".git" not in deny:
            deny.add(".git")
        self.safety["deny_paths"] = sorted(deny)

    def build_target(self, name: str, *, agent_config: AgentConfig | None = None) -> TargetAdapter:
        spec = self.targets.get(name)
        if spec is None:
            raise ValueError(f"unknown target {name}; available: {', '.join(sorted(self.targets))}")
        kind = spec.type.lower()
        options = dict(spec.config)
        for key in ("cwd", "env_allowlist", "health_path", "startup_timeout_s"):
            options.pop(key, None)
        if kind in {"http_openai", "openai", "http"}:
            return OpenAIHttpTarget(
                base_url=str(options.pop("base_url", "")),
                model=str(options.pop("model", "")),
                api_key=options.pop("api_key", None),
                api_key_env=str(options.pop("api_key_env", "")),
                timeout_s=int(options.pop("timeout_s", 120)),
                max_retries=int(options.pop("max_retries", 2)),
                extra_headers=dict(options.pop("headers", {}) or {}),
            )
        if kind in {"evolva_native", "native", "builtin"}:
            return EvolvaTargetAdapter(agent_config or AgentConfig(root=self.root), **options)
        if kind in {"http_json", "http-custom", "json_http", "rest"}:
            request_spec = {
                key: spec.config[key]
                for key in ("path", "method", "headers", "request", "response", "stream", "session", "health_path")
                if key in spec.config
            }
            return JsonHttpTarget(
                base_url=str(options.pop("base_url", "")),
                spec=request_spec,
                model=str(options.pop("model", "")),
                api_key=options.pop("api_key", None),
                api_key_env=str(options.pop("api_key_env", "")),
                timeout_s=int(options.pop("timeout_s", 120)),
                max_retries=int(options.pop("max_retries", 2)),
                scenario_aliases=self.scenario_aliases,
            )
        if kind in {"process_http", "process"}:
            from evolva.connectors.process_http import ProcessHttpTarget

            request_spec = {
                key: spec.config[key]
                for key in ("path", "method", "headers", "request", "response", "stream", "session", "health_path")
                if key in spec.config
            }
            return ProcessHttpTarget(
                project_root=self.root,
                command=[str(item) for item in spec.config.get("command", [])],
                cwd=str(spec.config.get("cwd", ".")),
                health_path=str(spec.config.get("health_path", "/health")),
                port=int(spec.config.get("port", 3000)),
                startup_timeout_s=int(spec.config.get("startup_timeout_s", 60)),
                env_allowlist=[str(item) for item in spec.config.get("env_allowlist", [])],
                base_url=str(spec.config.get("base_url", "")),
                base_path=str(spec.config.get("base_path", "")),
                protocol=str(spec.config.get("protocol", "")),
                request_spec=request_spec or None,
                model=str(spec.config.get("model", "")),
                api_key_env=str(spec.config.get("api_key_env", "")),
                timeout_s=int(spec.config.get("timeout_s", 120)),
                scenario_aliases=self.scenario_aliases,
            )
        if kind in {"mcp", "mcp_stdio", "mcp-stdio"}:
            from evolva.connectors.mcp_stdio import MCPStdioTarget

            return MCPStdioTarget(
                command=[str(item) for item in spec.config.get("command", [])],
                # cwd is popped off `options` above, so read it from the raw spec config.
                cwd=str(spec.config.get("cwd") or "."),
                env=dict(spec.config.get("env", {}) or {}),
                tool=str(spec.config.get("tool", "chat")),
                arg_name=str(spec.config.get("arg_name", "")),
                timeout_s=int(spec.config.get("timeout_s", 120)),
                startup_timeout_s=int(spec.config.get("startup_timeout_s", 60)),
            )
        raise ValueError(f"unknown target type: {spec.type}")


def _load_manifest(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - yaml ships with langgraph
            raise RuntimeError("PyYAML is required to read YAML project manifests") from exc
        return yaml.safe_load(text)
    return json.loads(text)
