from __future__ import annotations

import os
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evolva.agent.credentials import credential_account, credential_backend, delete_secret, get_secret, set_secret


ROOT_ENV = "EVOLVA_ROOT"
RUNTIME_HOME_ENV = "EVOLVA_RUNTIME_HOME"

LLM_CONFIG_KEYS = {
    "api_key",
    "model",
    "base_url",
    "api_mode",
    "temperature",
    "request_timeout",
    "llm_retry_backoff",
    "llm_retry_jitter",
    "llm_max_response_bytes",
    "llm_structured_retries",
    "llm_input_cost_per_million",
    "llm_output_cost_per_million",
    "memory_context_min_confidence",
}


def default_root() -> Path:
    raw = os.getenv(ROOT_ENV)
    if raw:
        return Path(raw).expanduser().resolve()
    return Path.cwd().resolve()


def default_runtime_home(root: Path | None = None) -> Path:
    root = (root or default_root()).resolve()
    raw = os.getenv(RUNTIME_HOME_ENV)
    if raw:
        candidate = Path(raw).expanduser()
        return candidate if candidate.is_absolute() else (root / candidate).resolve()
    return root / ".evolva"


def default_runtime_path(*parts: str, root: Path | None = None) -> Path:
    return default_runtime_home(root) / Path(*parts)


def _read_runtime_config(path: Path, *, honor_disable: bool = True) -> dict[str, Any]:
    if (honor_disable and os.getenv("EVOLVA_DISABLE_RUNTIME_CONFIG") == "1") or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def load_runtime_config(path: Path | None = None) -> dict[str, Any]:
    """Load local, git-ignored Evolva runtime settings.

    The file is intentionally separate from tracked project configuration so a
    user can configure provider credentials from the TUI without exporting env
    vars or risking a commit of secrets.
    """

    explicit_path = path is not None
    path = path or default_runtime_path("runtime", "config.json")
    data = _read_runtime_config(path, honor_disable=not explicit_path)
    account = data.get("api_key_ref")
    if credential_backend() == "keyring" and isinstance(account, str):
        secret = get_secret(account)
        if secret:
            data["api_key"] = secret
    return data


def save_runtime_config(updates: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    """Persist allowed local runtime settings with owner-only permissions."""

    path = path or default_runtime_path("runtime", "config.json")
    data = _read_runtime_config(path, honor_disable=False)
    for key, value in updates.items():
        if key not in LLM_CONFIG_KEYS or value is None:
            continue
        if key == "api_key" and credential_backend() == "keyring":
            account = credential_account(path, key)
            set_secret(account, str(value))
            data.pop("api_key", None)
            data["api_key_ref"] = account
            continue
        data[key] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return data


def remove_runtime_config_keys(keys: list[str], path: Path | None = None) -> dict[str, Any]:
    """Remove selected keys from the local runtime settings file."""

    path = path or default_runtime_path("runtime", "config.json")
    data = _read_runtime_config(path, honor_disable=False)
    for key in keys:
        if key == "api_key" and isinstance(data.get("api_key_ref"), str):
            delete_secret(str(data["api_key_ref"]))
            data.pop("api_key_ref", None)
        data.pop(key, None)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return data


def _runtime_value(key: str, env_name: str, default: str | None = None) -> str | None:
    if env_name in os.environ:
        return os.environ.get(env_name)
    value = load_runtime_config().get(key)
    if value is None:
        return default
    return str(value)


def _runtime_float(key: str, env_name: str, default: float) -> float:
    raw = _runtime_value(key, env_name, str(default))
    try:
        return float(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default


def _runtime_bool(env_name: str, default: bool) -> bool:
    raw = os.getenv(env_name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _runtime_int(env_name: str, default: int) -> int:
    raw = os.getenv(env_name)
    try:
        return int(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default


def _runtime_int_value(key: str, env_name: str, default: int) -> int:
    raw = _runtime_value(key, env_name, str(default))
    try:
        return int(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default


def _runtime_paths(env_name: str) -> tuple[Path, ...]:
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return ()
    return tuple(Path(item).expanduser() for item in raw.split(os.pathsep) if item.strip())


def _runtime_csv(env_name: str) -> tuple[str, ...]:
    raw = os.getenv(env_name, "").strip()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def mask_secret(value: str | None) -> str:
    """Return a safe display form for secrets."""

    if not value:
        return "not configured"
    if len(value) <= 8:
        return "configured"
    return f"configured (...{value[-4:]})"


@dataclass(frozen=True)
class AgentConfig:
    root: Path = field(default_factory=default_root)
    runtime_home: Path = field(default_factory=default_runtime_home)
    workspace: Path = field(default_factory=lambda: default_runtime_path("workspace"))
    memory_file: Path = field(default_factory=lambda: default_runtime_path("memory", "memory.jsonl"))
    skills_dir: Path = field(default_factory=lambda: default_runtime_path("skills"))
    context_file: Path = field(default_factory=lambda: default_runtime_path("context", "context.json"))
    sessions_dir: Path = field(default_factory=lambda: default_runtime_path("sessions"))
    todo_file: Path = field(default_factory=lambda: default_runtime_path("todo", "todos.json"))
    traces_dir: Path = field(default_factory=lambda: default_runtime_path("traces"))
    metrics_file: Path = field(default_factory=lambda: default_runtime_path("metrics", "metrics.jsonl"))
    alerts_file: Path = field(default_factory=lambda: default_runtime_path("metrics", "alerts.jsonl"))
    artifacts_file: Path = field(default_factory=lambda: default_runtime_path("artifacts", "manifest.jsonl"))
    policy_audit_file: Path = field(default_factory=lambda: default_runtime_path("policy", "audit.jsonl"))
    eval_results_dir: Path = field(default_factory=lambda: default_runtime_path("eval_results"))
    dreams_dir: Path = field(default_factory=lambda: default_runtime_path("dreams"))
    workflows_dir: Path = field(default_factory=lambda: default_runtime_path("workflows"))
    loops_dir: Path = field(default_factory=lambda: default_runtime_path("loops"))
    loop_runs_dir: Path = field(default_factory=lambda: default_runtime_path("loop_runs"))
    checkpoints_dir: Path = field(default_factory=lambda: default_runtime_path("checkpoints"))
    file_checkpoints_dir: Path = field(default_factory=lambda: default_runtime_path("file_checkpoints"))
    runtime_config_file: Path = field(default_factory=lambda: default_runtime_path("runtime", "config.json"))
    mcp_config_file: Path = field(default_factory=lambda: default_runtime_path("mcp", "servers.json"))
    mcp_tools_cache_file: Path = field(default_factory=lambda: default_runtime_path("mcp", "tools-cache.json"))
    repo_index_file: Path = field(default_factory=lambda: default_runtime_path("repo_index", "index.json"))
    rag_index_file: Path = field(default_factory=lambda: default_runtime_path("rag", "index.json"))
    sandbox_allow_shell: bool = os.getenv("EVOLVA_SANDBOX_ALLOW_SHELL", "1") != "0"
    sandbox_backend: str = os.getenv("EVOLVA_SANDBOX_BACKEND", "local")
    sandbox_container_image: str = os.getenv("EVOLVA_SANDBOX_CONTAINER_IMAGE", "python:3.12-slim")
    sandbox_container_network: str = os.getenv("EVOLVA_SANDBOX_CONTAINER_NETWORK", "none")
    sandbox_container_read_only: bool = _runtime_bool("EVOLVA_SANDBOX_CONTAINER_READ_ONLY", True)
    sandbox_container_memory: str = os.getenv("EVOLVA_SANDBOX_CONTAINER_MEMORY", "512m")
    sandbox_container_cpus: str = os.getenv("EVOLVA_SANDBOX_CONTAINER_CPUS", "1")
    sandbox_container_pids_limit: int = _runtime_int("EVOLVA_SANDBOX_CONTAINER_PIDS_LIMIT", 128)
    sandbox_container_user: str = os.getenv("EVOLVA_SANDBOX_CONTAINER_USER", "")
    sandbox_writable_roots: tuple[Path, ...] = field(default_factory=lambda: _runtime_paths("EVOLVA_SANDBOX_WRITABLE_ROOTS"))
    sandbox_rollback_on_failure: bool = field(default_factory=lambda: _runtime_bool("EVOLVA_SANDBOX_ROLLBACK_ON_FAILURE", True))
    sandbox_snapshot_roots: tuple[Path, ...] = field(default_factory=lambda: _runtime_paths("EVOLVA_SANDBOX_SNAPSHOT_ROOTS"))
    sandbox_max_snapshot_bytes: int = field(default_factory=lambda: _runtime_int("EVOLVA_SANDBOX_MAX_SNAPSHOT_BYTES", 5_000_000))
    tracing_enabled: bool = os.getenv("EVOLVA_TRACING", "1") != "0"
    observability_enabled: bool = os.getenv("EVOLVA_OBSERVABILITY", "1") != "0"
    metrics_retention_records: int = field(default_factory=lambda: _runtime_int("EVOLVA_METRICS_RETENTION_RECORDS", 10_000))
    alerts_retention_records: int = field(default_factory=lambda: _runtime_int("EVOLVA_ALERTS_RETENTION_RECORDS", 2_000))
    policy_file: Path | None = field(default_factory=lambda: Path(os.environ["EVOLVA_POLICY_FILE"]).expanduser() if os.getenv("EVOLVA_POLICY_FILE") else None)
    profile: str = os.getenv("EVOLVA_PROFILE", "dev")
    model: str = field(default_factory=lambda: _runtime_value("model", "OPENAI_MODEL", "gpt-4o-mini") or "gpt-4o-mini")
    model_fast: str = field(default_factory=lambda: os.getenv("EVOLVA_MODEL_FAST", "").strip())
    model_coding: str = field(default_factory=lambda: os.getenv("EVOLVA_MODEL_CODING", "").strip())
    model_reasoning: str = field(default_factory=lambda: os.getenv("EVOLVA_MODEL_REASONING", "").strip())
    model_fallbacks: tuple[str, ...] = field(default_factory=lambda: _runtime_csv("EVOLVA_MODEL_FALLBACKS"))
    model_routing_enabled: bool = field(default_factory=lambda: _runtime_bool("EVOLVA_MODEL_ROUTING", True))
    api_key: str | None = field(default_factory=lambda: _runtime_value("api_key", "OPENAI_API_KEY", None))
    base_url: str = field(default_factory=lambda: _runtime_value("base_url", "OPENAI_BASE_URL", "https://api.openai.com/v1") or "https://api.openai.com/v1")
    llm_api_mode: str = field(default_factory=lambda: (_runtime_value("api_mode", "EVOLVA_LLM_API_MODE", "auto") or "auto").strip().lower())
    temperature: float = field(default_factory=lambda: _runtime_float("temperature", "OPENAI_TEMPERATURE", 0.2))
    request_timeout: int = field(default_factory=lambda: _runtime_int_value("request_timeout", "OPENAI_REQUEST_TIMEOUT", 180))
    llm_max_retries: int = field(default_factory=lambda: _runtime_int("EVOLVA_LLM_MAX_RETRIES", 2))
    llm_retry_backoff: float = field(default_factory=lambda: _runtime_float("llm_retry_backoff", "EVOLVA_LLM_RETRY_BACKOFF", 0.25))
    llm_retry_jitter: float = field(default_factory=lambda: _runtime_float("llm_retry_jitter", "EVOLVA_LLM_RETRY_JITTER", 0.1))
    llm_max_response_bytes: int = field(default_factory=lambda: _runtime_int_value("llm_max_response_bytes", "EVOLVA_LLM_MAX_RESPONSE_BYTES", 10_000_000))
    llm_structured_retries: int = field(default_factory=lambda: _runtime_int_value("llm_structured_retries", "EVOLVA_LLM_STRUCTURED_RETRIES", 1))
    llm_input_cost_per_million: float = field(default_factory=lambda: _runtime_float("llm_input_cost_per_million", "EVOLVA_LLM_INPUT_COST_PER_MILLION", 0.0))
    llm_output_cost_per_million: float = field(default_factory=lambda: _runtime_float("llm_output_cost_per_million", "EVOLVA_LLM_OUTPUT_COST_PER_MILLION", 0.0))
    mcp_tools_cache_ttl: int = field(default_factory=lambda: _runtime_int("EVOLVA_MCP_TOOLS_CACHE_TTL", 300))
    memory_context_min_confidence: float = field(default_factory=lambda: _runtime_float("memory_context_min_confidence", "EVOLVA_MEMORY_CONTEXT_MIN_CONFIDENCE", 0.5))
    memory_namespace: str = field(default_factory=lambda: os.getenv("EVOLVA_MEMORY_NAMESPACE", "default").strip() or "default")
    memory_require_verification: bool = field(default_factory=lambda: _runtime_bool("EVOLVA_MEMORY_REQUIRE_VERIFICATION", False))
    rag_enabled: bool = field(default_factory=lambda: _runtime_bool("EVOLVA_RAG_ENABLED", True))
    rag_namespace: str = field(default_factory=lambda: os.getenv("EVOLVA_RAG_NAMESPACE", "default").strip() or "default")
    rag_allowed_namespaces: tuple[str, ...] = field(default_factory=lambda: _runtime_csv("EVOLVA_RAG_ALLOWED_NAMESPACES"))
    rag_embedding_provider: str = field(default_factory=lambda: os.getenv("EVOLVA_RAG_EMBEDDING_PROVIDER", "").strip())
    rag_max_source_bytes: int = field(default_factory=lambda: _runtime_int("EVOLVA_RAG_MAX_SOURCE_BYTES", 2_000_000))
    rag_chunk_chars: int = field(default_factory=lambda: _runtime_int("EVOLVA_RAG_CHUNK_CHARS", 1_200))
    rag_chunk_overlap: int = field(default_factory=lambda: _runtime_int("EVOLVA_RAG_CHUNK_OVERLAP", 160))
    rag_max_chunks_per_source: int = field(default_factory=lambda: _runtime_int("EVOLVA_RAG_MAX_CHUNKS_PER_SOURCE", 2_000))
    rag_max_total_chunks: int = field(default_factory=lambda: _runtime_int("EVOLVA_RAG_MAX_TOTAL_CHUNKS", 50_000))
    rag_top_k: int = field(default_factory=lambda: _runtime_int("EVOLVA_RAG_TOP_K", 6))
    rag_min_score: float = field(default_factory=lambda: _runtime_float("rag_min_score", "EVOLVA_RAG_MIN_SCORE", 0.01))
    rag_min_semantic_score: float = field(default_factory=lambda: _runtime_float("rag_min_semantic_score", "EVOLVA_RAG_MIN_SEMANTIC_SCORE", 0.35))
    rag_embedding_batch_size: int = field(default_factory=lambda: _runtime_int("EVOLVA_RAG_EMBEDDING_BATCH_SIZE", 32))
    rag_context_max_chars: int = field(default_factory=lambda: _runtime_int("EVOLVA_RAG_CONTEXT_MAX_CHARS", 4_000))
    multi_agent_max_roles: int = field(default_factory=lambda: _runtime_int("EVOLVA_MULTI_AGENT_MAX_ROLES", 4))
    multi_agent_tool_steps: int = field(default_factory=lambda: _runtime_int("EVOLVA_MULTI_AGENT_TOOL_STEPS", 2))
    multi_agent_auto_route: bool = field(default_factory=lambda: _runtime_bool("EVOLVA_MULTI_AGENT_AUTO_ROUTE", False))
    multi_agent_auto_route_max_roles: int = field(default_factory=lambda: _runtime_int("EVOLVA_MULTI_AGENT_AUTO_ROUTE_MAX_ROLES", 4))
    prompt_tool_limit: int = field(default_factory=lambda: _runtime_int("EVOLVA_PROMPT_TOOL_LIMIT", 8))
    prompt_context_max_chars: int = field(default_factory=lambda: _runtime_int("EVOLVA_PROMPT_CONTEXT_MAX_CHARS", 8_000))
    prompt_history_max_chars: int = field(default_factory=lambda: _runtime_int("EVOLVA_PROMPT_HISTORY_MAX_CHARS", 12_000))
    prompt_scratch_max_chars: int = field(default_factory=lambda: _runtime_int("EVOLVA_PROMPT_SCRATCH_MAX_CHARS", 8_000))
    tool_router_enabled: bool = field(default_factory=lambda: _runtime_bool("EVOLVA_TOOL_ROUTER", True))
    llm_native_tools: bool = field(default_factory=lambda: _runtime_bool("EVOLVA_LLM_NATIVE_TOOLS", True))
    agent_max_recovery_attempts: int = field(default_factory=lambda: _runtime_int("EVOLVA_AGENT_MAX_RECOVERY_ATTEMPTS", 2))
    agent_max_repeated_actions: int = field(default_factory=lambda: _runtime_int("EVOLVA_AGENT_MAX_REPEATED_ACTIONS", 1))
    dream_require_verification: bool = field(default_factory=lambda: _runtime_bool("EVOLVA_DREAM_REQUIRE_VERIFICATION", True))
    max_steps: int = int(os.getenv("EVOLVA_MAX_STEPS", "8"))
    auto_evolve: bool = os.getenv("EVOLVA_AUTO_EVOLVE", "1") != "0"

    def __post_init__(self) -> None:
        root = Path(self.root).expanduser().resolve()
        object.__setattr__(self, "root", root)
        default_config_root = default_root()
        if self.runtime_home == default_runtime_home(default_config_root) and root != default_config_root:
            object.__setattr__(self, "runtime_home", default_runtime_home(self.root))
        self._relocate_default_path("workspace", "workspace")
        self._relocate_default_path("memory_file", "memory", "memory.jsonl")
        self._relocate_default_path("skills_dir", "skills")
        self._relocate_default_path("context_file", "context", "context.json")
        self._relocate_default_path("sessions_dir", "sessions")
        self._relocate_default_path("todo_file", "todo", "todos.json")
        self._relocate_default_path("traces_dir", "traces")
        self._relocate_default_path("metrics_file", "metrics", "metrics.jsonl")
        self._relocate_default_path("alerts_file", "metrics", "alerts.jsonl")
        self._relocate_default_path("artifacts_file", "artifacts", "manifest.jsonl")
        self._relocate_default_path("policy_audit_file", "policy", "audit.jsonl")
        self._relocate_default_path("eval_results_dir", "eval_results")
        self._relocate_default_path("dreams_dir", "dreams")
        self._relocate_default_path("workflows_dir", "workflows")
        self._relocate_default_path("loops_dir", "loops")
        self._relocate_default_path("loop_runs_dir", "loop_runs")
        self._relocate_default_path("checkpoints_dir", "checkpoints")
        self._relocate_default_path("file_checkpoints_dir", "file_checkpoints")
        self._relocate_default_path("runtime_config_file", "runtime", "config.json")
        self._relocate_default_path("mcp_config_file", "mcp", "servers.json")
        self._relocate_default_path("mcp_tools_cache_file", "mcp", "tools-cache.json")
        self._relocate_default_path("repo_index_file", "repo_index", "index.json")
        self._relocate_default_path("rag_index_file", "rag", "index.json")

    def _relocate_default_path(self, attr: str, *parts: str) -> None:
        current = getattr(self, attr)
        if current == default_runtime_path(*parts):
            object.__setattr__(self, attr, Path(self.runtime_home) / Path(*parts))

    def ensure_dirs(self) -> None:
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.memory_file.parent.mkdir(parents=True, exist_ok=True)
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        self.context_file.parent.mkdir(parents=True, exist_ok=True)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.todo_file.parent.mkdir(parents=True, exist_ok=True)
        self.traces_dir.mkdir(parents=True, exist_ok=True)
        self.metrics_file.parent.mkdir(parents=True, exist_ok=True)
        self.alerts_file.parent.mkdir(parents=True, exist_ok=True)
        self.artifacts_file.parent.mkdir(parents=True, exist_ok=True)
        self.policy_audit_file.parent.mkdir(parents=True, exist_ok=True)
        self.eval_results_dir.mkdir(parents=True, exist_ok=True)
        self.dreams_dir.mkdir(parents=True, exist_ok=True)
        self.workflows_dir.mkdir(parents=True, exist_ok=True)
        self.loops_dir.mkdir(parents=True, exist_ok=True)
        self.loop_runs_dir.mkdir(parents=True, exist_ok=True)
        self.checkpoints_dir.mkdir(parents=True, exist_ok=True)
        self.file_checkpoints_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_config_file.parent.mkdir(parents=True, exist_ok=True)
        self.mcp_config_file.parent.mkdir(parents=True, exist_ok=True)
        self.mcp_tools_cache_file.parent.mkdir(parents=True, exist_ok=True)
        self.repo_index_file.parent.mkdir(parents=True, exist_ok=True)
        self.rag_index_file.parent.mkdir(parents=True, exist_ok=True)
