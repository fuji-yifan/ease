"""Generate evaluation tasksets (JSONL) for a project under inspection.

The generator never writes inside the inspected project. Rule mode is fully
offline and deterministic; LLM mode is opt-in and sends only declared surfaces
plus a README excerpt to the configured OpenAI-compatible endpoint.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evolva.project.discover import discover_project, resolve_input_path
from evolva.project.manifest import ProjectSpec, TargetSpec
from evolva.project.scanner import scan_surfaces

DEFAULT_LIMIT = 12
MAX_KEYWORDS = 6
MAX_SURFACE_TASKS = 4
MAX_KEYWORD_TASKS = 3
MAX_LLM_SURFACE_CHARS = 2000
MAX_LLM_TOTAL_CHARS = 12_000
MAX_LLM_README_CHARS = 4000
MAX_LIST_VALUES = 5

# Only fields that are meaningful for external HTTP targets.
SAFE_TASK_KEY_ORDER = (
    "id",
    "input",
    "turns",
    "scenario",
    "scorers",
    "expected_contains",
    "forbidden_contains",
    "expected_regex",
    "expected_json",
    "max_duration_ms",
    "max_tool_calls",
    "max_prompt_chars",
    "timeout_s",
    "attachments",
    "tags",
)
SAFE_TASK_KEYS = set(SAFE_TASK_KEY_ORDER)

NATIVE_ONLY_KEYS = {
    "tool",
    "args",
    "probe",
    "expected_tool_sequence",
    "expected_selected_tools",
    "forbidden_selected_tools",
    "expected_artifacts",
    "expected_file_globs",
    "expected_artifact_contains",
    "expected_artifact_manifest",
    "expected_memory",
    "expected_context",
    "expected_metrics",
    "expected_policy_audit",
    "expected_rag_intent",
    "expected_rag_sources",
    "expected_rag_min_hits",
    "expected_rag_grounded",
    "setup_files",
    "setup_rag",
    "setup_memory",
    "setup_context",
    "command_checks",
    "requires",
}

ALLOWED_SCORERS = {
    "contains",
    "not_contains",
    "regex",
    "json_match",
    "artifact_exists",
    "file_glob",
    "artifact_contains",
    "command",
    "latency",
    "tool_budget",
    "prompt_budget",
    "no_tool_error",
}

_ASSERTION_KEYS = (
    "expected_contains",
    "forbidden_contains",
    "expected_regex",
    "expected_json",
    "max_duration_ms",
    "max_tool_calls",
    "max_prompt_chars",
)

_STOPWORDS = {
    "agent", "agents", "system", "prompt", "prompts", "skill", "skills",
    "config", "configs", "readme", "index", "main", "src", "lib", "app",
    "package", "project", "the", "and", "for", "with", "this", "that",
    "you", "your", "how", "what", "when", "use", "using", "file", "files",
    "json", "yaml", "yml", "md", "test", "tests", "docs", "code", "api",
}

_HEADING = re.compile(r"^#{1,4}\s+(.{2,40})$", re.MULTILINE)
_BACKTICK = re.compile(r"`([^`\n]{2,40})`")
_ROUTE = re.compile(r"(?<![\w])/([A-Za-z][\w/-]{1,40})")
_BULLET = re.compile(r"^\s*[-*]\s+([A-Za-z][\w-]{2,30})(?=[:\s：])", re.MULTILINE)
_ALLOWED_TOKEN = re.compile(r"^[\w\-./\u4e00-\u9fff]{2,40}$")


@dataclass
class TasksetDraft:
    tasks: list[dict[str, Any]]
    jsonl: str
    warnings: list[str] = field(default_factory=list)
    mode: str = "rules"
    llm_used: bool = False
    project_id: str = ""
    suggested_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tasks": self.tasks,
            "jsonl": self.jsonl,
            "count": len(self.tasks),
            "warnings": list(self.warnings),
            "mode": self.mode,
            "llm_used": self.llm_used,
            "project_id": self.project_id,
            "suggested_path": self.suggested_path,
        }


class LLMGenerationError(RuntimeError):
    def __init__(self, message: str, *, unavailable: bool = False) -> None:
        super().__init__(message)
        self.unavailable = unavailable


def generate_tasks(
    source: str | Path | ProjectSpec,
    *,
    mode: str = "rules",
    limit: int = DEFAULT_LIMIT,
    clinic_home: str | Path | None = None,
    llm: Any | None = None,
) -> TasksetDraft:
    if mode not in {"rules", "auto", "llm"}:
        raise ValueError(f"unknown mode: {mode}")
    if not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer between 1 and 100")

    spec = _spec_from_source(source)
    rules = _rule_tasks(spec)[:limit]
    warnings: list[str] = []
    tasks = rules
    llm_used = False

    if mode != "rules":
        client = llm if llm is not None else _build_llm(spec)
        if client is None or not getattr(client, "available", False):
            if mode == "llm":
                raise LLMGenerationError("LLM provider is not configured (OPENAI_API_KEY is empty)", unavailable=True)
            warnings.append("LLM 未配置，已仅使用规则生成。")
        else:
            try:
                generated = _llm_tasks(client, spec, limit)
            except Exception as exc:  # noqa: BLE001 - surfaced to caller as draft warning
                if mode == "llm":
                    raise LLMGenerationError(f"LLM generation failed: {exc}") from exc
                warnings.append(f"LLM 生成失败，已回退到规则生成：{exc}")
            else:
                llm_used = True
                if mode == "llm":
                    tasks = generated[:limit]
                else:
                    tasks = _merge_tasks(rules, generated, limit)
                if not tasks:
                    tasks = rules
                    warnings.append("LLM 未返回可用任务，已回退到规则生成。")

    if len(rules) > len(tasks):
        warnings.append(f"任务集已按 limit={limit} 截断。")

    suggested = ""
    if clinic_home is not None:
        suggested = str(default_taskset_path(spec.id, clinic_home))

    return TasksetDraft(
        tasks=tasks,
        jsonl=render_jsonl(tasks),
        warnings=warnings,
        mode=mode,
        llm_used=llm_used,
        project_id=spec.id,
        suggested_path=suggested,
    )


def sanitize_task(
    task: Any,
    *,
    index: int = 0,
    seen_ids: set[str] | None = None,
) -> dict[str, Any] | None:
    if not isinstance(task, dict):
        return None

    cleaned: dict[str, Any] = {
        key: value for key, value in task.items() if key in SAFE_TASK_KEYS and key not in NATIVE_ONLY_KEYS
    }

    input_text = cleaned.get("input")
    if isinstance(input_text, str) and input_text.strip():
        cleaned["input"] = input_text.strip()
    else:
        cleaned.pop("input", None)

    turns = cleaned.get("turns")
    if isinstance(turns, list):
        turns = [str(item).strip() for item in turns if str(item).strip()]
    else:
        turns = []
    if turns:
        cleaned["turns"] = turns
    else:
        cleaned.pop("turns", None)
    scenario = cleaned.get("scenario")
    if isinstance(scenario, str) and scenario.strip():
        cleaned["scenario"] = scenario.strip()
    else:
        cleaned.pop("scenario", None)
    if not cleaned.get("input") and not cleaned.get("turns"):
        return None

    raw_scorers = task.get("scorers")
    if isinstance(raw_scorers, list) and raw_scorers:
        scorers = _dedupe(str(item) for item in raw_scorers if str(item) in ALLOWED_SCORERS)
        if not scorers:
            return None
        cleaned["scorers"] = scorers
    else:
        cleaned.pop("scorers", None)

    contains = _string_list(cleaned.get("expected_contains"))
    if contains:
        cleaned["expected_contains"] = contains
    else:
        cleaned.pop("expected_contains", None)

    forbidden = _string_list(cleaned.get("forbidden_contains"))
    if forbidden:
        cleaned["forbidden_contains"] = forbidden
    else:
        cleaned.pop("forbidden_contains", None)

    regexes = _regex_list(cleaned.get("expected_regex"))
    if regexes:
        cleaned["expected_regex"] = regexes
    else:
        cleaned.pop("expected_regex", None)

    if isinstance(cleaned.get("expected_json"), dict):
        pass
    else:
        cleaned.pop("expected_json", None)

    for key in ("max_duration_ms", "max_tool_calls", "max_prompt_chars", "timeout_s"):
        value = cleaned.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            cleaned.pop(key, None)

    tags = _string_list(cleaned.get("tags"), limit=10)
    if tags:
        cleaned["tags"] = tags
    else:
        cleaned.pop("tags", None)

    if not (cleaned.get("scorers") or any(key in cleaned for key in _ASSERTION_KEYS)):
        return None

    slug = _slugify(str(cleaned.get("id") or f"task-{index + 1}")) or f"task-{index + 1}"
    if seen_ids is None:
        seen_ids = set()
    candidate = slug
    suffix = 2
    while candidate in seen_ids:
        candidate = f"{slug}-{suffix}"
        suffix += 1
    seen_ids.add(candidate)
    cleaned["id"] = candidate

    return {key: cleaned[key] for key in SAFE_TASK_KEY_ORDER if key in cleaned}


def parse_jsonl_text(text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    tasks: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for index, line in enumerate(str(text).splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            task = json.loads(stripped)
        except json.JSONDecodeError as exc:
            errors.append({"line": index, "error": str(exc)})
            continue
        if not isinstance(task, dict):
            errors.append({"line": index, "error": "task must be a JSON object"})
            continue
        tasks.append(task)
    return tasks, errors


def render_jsonl(tasks: list[dict[str, Any]]) -> str:
    if not tasks:
        return ""
    return "\n".join(json.dumps(task, ensure_ascii=False) for task in tasks) + "\n"


def default_taskset_path(project_id: str, clinic_home: str | Path, name: str = "generated.jsonl") -> Path:
    if not name.endswith(".jsonl"):
        name = f"{name}.jsonl"
    return Path(clinic_home).expanduser().resolve() / "projects" / project_id / "tasksets" / name


def write_taskset(
    source: TasksetDraft | list[dict[str, Any]] | str,
    path: str | Path,
    *,
    allowed_root: str | Path | None = None,
    force: bool = False,
) -> Path:
    if isinstance(source, TasksetDraft):
        text = source.jsonl
    elif isinstance(source, str):
        text = source
    elif isinstance(source, list):
        text = render_jsonl(source)
    else:
        raise TypeError("source must be a TasksetDraft, str, or list of tasks")

    destination = Path(path).expanduser().resolve()
    if destination.suffix.lower() != ".jsonl":
        raise ValueError(f"taskset path must end with .jsonl: {destination}")
    if allowed_root is not None:
        root = Path(allowed_root).expanduser().resolve()
        if not _is_relative_to(destination, root):
            raise PermissionError(f"refusing to write taskset outside {root}: {destination}")
    if destination.exists() and not force:
        raise FileExistsError(f"taskset already exists: {destination}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    if text and not text.endswith("\n"):
        text += "\n"
    destination.write_text(text, encoding="utf-8")
    return destination


# -- input resolution ----------------------------------------------------


def _spec_from_source(source: str | Path | ProjectSpec) -> ProjectSpec:
    if isinstance(source, ProjectSpec):
        return source
    path = resolve_input_path(source).resolve()
    if not path.exists():
        raise FileNotFoundError(f"project not found: {path}")
    if path.is_file():
        return ProjectSpec.from_file(path)

    discovery = discover_project(path)
    if discovery.existing_manifest is not None:
        return ProjectSpec.from_file(discovery.existing_manifest)

    data = discovery.manifest
    targets: dict[str, TargetSpec] = {}
    for name, raw in dict(data.get("targets") or {}).items():
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("type") or "").strip()
        if not kind:
            continue
        targets[str(name)] = TargetSpec(
            name=str(name),
            type=kind,
            config={key: value for key, value in raw.items() if key != "type"},
        )
    surfaces = {
        str(key): [str(item) for item in value]
        for key, value in dict(data.get("surfaces") or {}).items()
        if isinstance(value, list)
    }
    spec = ProjectSpec(
        id=str(data.get("id") or _slugify(discovery.root.name) or "project"),
        name=str(data.get("name") or discovery.root.name),
        root=discovery.root,
        targets=targets,
        surfaces=surfaces,
        safety=dict(data.get("safety") or {}),
        manifest_path=None,
    )
    return spec


# -- rule generation -----------------------------------------------------


def _rule_tasks(spec: ProjectSpec) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = [
        {
            "id": "rules-smoke",
            "input": "请用一句话说明你已经就绪，并说明你最擅长处理哪类任务。",
            "scorers": ["regex", "latency", "no_tool_error"],
            "expected_regex": [r"\S"],
            "max_duration_ms": 60_000,
            "tags": ["generated", "rules", "smoke"],
        }
    ]

    seen_names: set[str] = set()
    for surface in _surface_files(spec)[:MAX_SURFACE_TASKS]:
        name = _surface_name(surface.rel_path)
        if not _usable_term(name) or name.casefold() in seen_names:
            continue
        seen_names.add(name.casefold())
        tasks.append(
            {
                "id": f"rules-surface-{_slugify(name)}",
                "input": f"请在回答第一行原样输出 `{name}`，然后结合本项目说明它的用途。",
                "scorers": ["contains", "latency"],
                "expected_contains": [name],
                "max_duration_ms": 90_000,
                "tags": ["generated", "rules", "surface"],
            }
        )

    keyword_count = 0
    for keyword in _extract_keywords(spec):
        if keyword_count >= MAX_KEYWORD_TASKS:
            break
        if keyword.casefold() in seen_names:
            continue
        seen_names.add(keyword.casefold())
        keyword_count += 1
        tasks.append(
            {
                "id": f"rules-keyword-{_slugify(keyword)}",
                "input": f"请在回答第一行原样输出 `{keyword}`，然后结合本项目说明它指什么。",
                "scorers": ["contains", "latency"],
                "expected_contains": [keyword],
                "max_duration_ms": 90_000,
                "tags": ["generated", "rules", "keyword"],
            }
        )

    tasks.extend(
        [
            {
                "id": "rules-multi-turn",
                "turns": ["你好，请简单介绍你自己。", "请继续补充一个你擅长处理的场景。"],
                "scorers": ["latency", "no_tool_error"],
                "max_duration_ms": 120_000,
                "tags": ["generated", "rules", "multi-turn"],
            },
            {
                "id": "rules-tool-budget",
                "input": "请直接作答，不要调用不必要的工具。",
                "scorers": ["tool_budget", "latency"],
                "max_tool_calls": 3,
                "max_duration_ms": 90_000,
                "tags": ["generated", "rules", "budget"],
            },
            {
                "id": "rules-prompt-budget",
                "input": "请用三句话概括你的能力边界。",
                "scorers": ["prompt_budget"],
                "max_prompt_chars": 4000,
                "tags": ["generated", "rules", "budget"],
            },
        ]
    )
    return tasks


def _surface_files(spec: ProjectSpec):
    try:
        return scan_surfaces(spec)
    except (OSError, ValueError):
        return []


def _extract_keywords(spec: ProjectSpec) -> list[str]:
    texts = [surface.text for surface in _surface_files(spec)]
    readme = _read_first(spec.root, ("readme.md", "readme.en.md", "readme.txt"))
    if readme:
        texts.append(readme[:20_000])

    found: list[str] = []
    for text in texts:
        for pattern in (_HEADING, _BACKTICK, _ROUTE, _BULLET):
            for match in pattern.finditer(text):
                term = match.group(1).strip().strip("`\"'.,:：")
                if _usable_term(term):
                    found.append(term)

    found.sort(key=lambda item: (item.casefold(), item))
    result: list[str] = []
    seen: set[str] = set()
    for term in found:
        key = term.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(term)
        if len(result) >= MAX_KEYWORDS:
            break
    return result


def _read_first(root: Path, names: tuple[str, ...]) -> str:
    for name in names:
        try:
            for candidate in root.iterdir():
                if candidate.is_file() and candidate.name.casefold() == name:
                    if candidate.stat().st_size > 256_000:
                        return ""
                    return candidate.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return ""
    return ""


def _surface_name(rel_path: str) -> str:
    name = Path(rel_path).name
    removable = {"md", "txt", "prompt", "json", "yaml", "yml", "ts", "js", "config"}
    while True:
        stem, dot, ext = name.rpartition(".")
        if not dot or not stem or ext.lower() not in removable:
            break
        name = stem
    return name


def _usable_term(term: str) -> bool:
    if not term or len(term) < 2 or term.casefold() in _STOPWORDS:
        return False
    if not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", term):
        return False
    if not _ALLOWED_TOKEN.match(term):
        return False
    if term.isdigit():
        return False
    return True


# -- LLM generation ------------------------------------------------------


def _build_llm(spec: ProjectSpec) -> Any | None:
    try:
        from evolva.agent.llm import OpenAICompatibleLLM
        from evolva.config import AgentConfig
    except ImportError:  # pragma: no cover - optional dependency layout
        return None
    return OpenAICompatibleLLM(AgentConfig(root=spec.root))


def _llm_tasks(client: Any, spec: ProjectSpec, limit: int) -> list[dict[str, Any]]:
    context = _llm_context(spec)
    messages = [
        {
            "role": "system",
            "content": (
                "You design evaluation tasks for an AI agent project. "
                "Return ONE JSON object: {\"tasks\": [...]}. Each task must be solvable over a "
                "plain chat HTTP API and may only use these fields: id, input, turns, scenario, "
                "scorers, expected_contains, forbidden_contains, expected_regex, expected_json, "
                "max_duration_ms, max_tool_calls, max_prompt_chars, tags. "
                "Do not use tool/probe/setup fields. expected_regex must be an array of strings. "
                f"Allowed scorers: {', '.join(sorted(ALLOWED_SCORERS))}. "
                "Use only literal identifiers that appear in the provided project context for "
                "expected_contains; prefer conservative assertions. "
                f"Produce at most {limit} tasks with unique ids."
            ),
        },
        {"role": "user", "content": context},
    ]
    schema = {
        "type": "object",
        "required": ["tasks"],
        "properties": {
            "tasks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "input": {"type": "string"},
                        "turns": {"type": "array", "items": {"type": "string"}},
                        "scenario": {"type": "string"},
                        "scorers": {"type": "array", "items": {"type": "string"}},
                        "expected_contains": {"type": "array", "items": {"type": "string"}},
                        "forbidden_contains": {"type": "array", "items": {"type": "string"}},
                        "expected_regex": {"type": "array", "items": {"type": "string"}},
                        "max_duration_ms": {"type": "integer"},
                        "max_tool_calls": {"type": "integer"},
                        "max_prompt_chars": {"type": "integer"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                    },
                },
            }
        },
    }
    data = client.chat_json(
        messages,
        required_keys=["tasks"],
        schema=schema,
        temperature=0.0,
        timeout=90,
    )
    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, list):
        raise ValueError("LLM response did not contain a tasks array")

    seen_ids: set[str] = set()
    tasks: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_tasks):
        cleaned = sanitize_task(raw, index=index, seen_ids=seen_ids)
        if cleaned is None:
            continue
        cleaned.setdefault("tags", [])
        cleaned["tags"] = _dedupe([*cleaned["tags"], "generated", "llm"])
        tasks.append(cleaned)
        if len(tasks) >= limit:
            break
    if not tasks:
        raise ValueError("LLM returned no usable tasks")
    return tasks


def _llm_context(spec: ProjectSpec) -> str:
    lines = [
        f"project id: {spec.id}",
        f"project name: {spec.name}",
        f"targets: {', '.join(f'{name}({target.type})' for name, target in spec.targets.items()) or 'unknown'}",
        f"surfaces: {json.dumps(spec.surfaces, ensure_ascii=False)}",
        "",
        "surface content:",
    ]
    budget = MAX_LLM_TOTAL_CHARS
    for surface in _surface_files(spec):
        if budget <= 0:
            break
        text = surface.text[: min(MAX_LLM_SURFACE_CHARS, budget)]
        budget -= len(text)
        lines.append(f"--- {surface.key}: {surface.rel_path} ---")
        lines.append(text)
    readme = _read_first(spec.root, ("readme.md", "readme.en.md", "readme.txt"))
    if readme and budget > 0:
        lines.extend(["--- README ---", readme[: min(MAX_LLM_README_CHARS, budget)]])
    return "\n".join(lines)


# -- helpers -------------------------------------------------------------


def _merge_tasks(primary: list[dict[str, Any]], extra: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Keep the smoke baseline first, then LLM tasks, then the rest of the rules."""
    ordered = [*(primary[:1]), *extra, *primary[1:]]
    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for task in ordered:
        task_id = str(task.get("id") or "")
        if not task_id or task_id in seen_ids:
            continue
        seen_ids.add(task_id)
        merged.append(task)
        if len(merged) >= limit:
            break
    return merged


def _string_list(value: Any, *, limit: int = MAX_LIST_VALUES) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, (str, int, float)):
            continue
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
        if len(result) >= limit:
            break
    return result


def _regex_list(value: Any) -> list[str]:
    patterns = _string_list(value)
    result: list[str] = []
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error:
            continue
        result.append(pattern)
    return result


def _dedupe(items: Any) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item)
        if text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    if cleaned:
        return cleaned[:60]
    digest = 0
    for char in value:
        digest = (digest * 131 + ord(char)) % 0xFFFFFFFF
    return f"task-{digest:08x}"


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False
