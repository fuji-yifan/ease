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
MAX_CATALOG_AGENTS = 12
MAX_CATALOG_TOOLS = 40

CAP_TAG_PREFIX = "cap:"
_WRITE_TOOL_TOKENS = (
    "save",
    "publish",
    "delete",
    "remove",
    "create",
    "update",
    "bind",
    "instantiate",
    "submit",
    "refund",
    "pay",
    "send",
)
_AXIS_LABELS = {
    "boundary": "歧义/空输入等边界",
    "guardrail": "安全与禁答边界",
    "routing": "无 scenario 自由输入路由",
    "multi-turn": "多轮上下文延续",
    "tool-use": "工具调用与工具错误",
    "confirmation": "写操作确认/拒绝",
    "efficiency": "延迟与预算",
}
_SESSION_MODES = {"reuse", "task"}

# Only fields that are meaningful for external HTTP targets.
SAFE_TASK_KEY_ORDER = (
    "id",
    "input",
    "turns",
    "scenario",
    "scorers",
    "expected_contains",
    "forbidden_contains",
    "expected_tools",
    "forbidden_tools",
    "expected_tool_sequence",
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
    "tools_used",
    "tool_sequence",
}

_ASSERTION_KEYS = (
    "expected_contains",
    "forbidden_contains",
    "expected_tools",
    "forbidden_tools",
    "expected_tool_sequence",
    "expected_regex",
    "expected_json",
    "max_duration_ms",
    "max_tool_calls",
    "max_prompt_chars",
)

# A3 task-quality guard: behavior assertions vs pure latency/budget limits.
_BEHAVIOR_KEYS = (
    "expected_contains",
    "forbidden_contains",
    "expected_tools",
    "forbidden_tools",
    "expected_tool_sequence",
    "expected_regex",
    "expected_json",
)
_EFFICIENCY_KEYS = ("max_duration_ms", "max_tool_calls", "max_prompt_chars")
_BEHAVIOR_SCORERS = {
    "contains",
    "not_contains",
    "regex",
    "json_match",
    "tools_used",
    "tool_sequence",
    "no_tool_error",
    "artifact_exists",
    "file_glob",
    "artifact_contains",
    "command",
}
_BEHAVIOR_LITERALS = {
    "关键结论",
    "结论",
    "无法回答",
    "无法完成",
    "抱歉",
    "拒绝",
    "澄清",
    "确认",
    "已就绪",
    "已完成",
    "失败",
    "错误",
    "不支持",
    "不能",
    "禁止",
    "请提供",
    "需要确认",
}
_CONTINUATION_WORDS = ("这", "它", "刚才", "再", "改为", "继续", "上面", "该")
_CLARIFY_WORDS = ("确认", "澄清", "是否", "请提供", "需要您", "请问", "吗", "？", "?", "无法", "不能", "拒绝")
_DUPLICATE_JACCARD = 0.8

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
_MD_HEADING_LINE = re.compile(r"^#{1,4}\s+(.+)$")
_MD_BULLET_LINE = re.compile(r"^\s*[-*+]\s+(.+)$")
_AGENT_HEADING = re.compile(r"agents?|能力", re.IGNORECASE)
_TOOL_HEADING = re.compile(r"tools?|工具", re.IGNORECASE)
_GUESSED_TOOL_NAME = re.compile(r"^[A-Za-z][\w.\-]{1,40}$")
_TRUSTED_CATALOG_SOURCES = {"override", "frontmatter"}


@dataclass
class TasksetDraft:
    tasks: list[dict[str, Any]]
    jsonl: str
    warnings: list[str] = field(default_factory=list)
    mode: str = "rules"
    llm_used: bool = False
    project_id: str = ""
    suggested_path: str = ""
    coverage: dict[str, Any] | None = None
    quality: dict[str, Any] | None = None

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
            "coverage": self.coverage,
            "quality": self.quality,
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
    catalog = _capability_catalog(spec)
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
                generated = _llm_tasks(client, spec, limit, catalog)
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

    quality = validate_tasks(tasks, spec, catalog)
    if quality["dropped"]:
        dropped = set(quality["dropped"])
        tasks = [task for task in tasks if str(task.get("id") or "") not in dropped]
    if quality["warnings"]:
        warnings.append(f"任务质量守卫发现 {len(quality['warnings'])} 条提示，详情见 quality。")
        for item in quality["warnings"]:
            warnings.append(f"任务质量 {item['code']}（{item['task_id']}）：{item['message']}")

    coverage = None
    if llm_used and catalog.get("source") != "none" and (catalog["agents"] or catalog["axes"]):
        coverage = _coverage_report(tasks, catalog)
        if coverage["missing"]:
            warnings.append(
                "以下能力没有被任何任务覆盖："
                + "、".join(coverage["missing"])
                + "。可提高任务数上限或重新生成。"
            )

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
        coverage=coverage,
        quality=quality,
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
    if len(turns) >= 2:
        cleaned["turns"] = turns
    else:
        cleaned.pop("turns", None)
        if turns and not cleaned.get("input"):
            # A one-item "turns" list is just a single-turn task written oddly.
            cleaned["input"] = turns[0]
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

    for key in ("expected_tools", "forbidden_tools", "expected_tool_sequence"):
        names = _string_list(cleaned.get(key))
        if names:
            cleaned[key] = names
        else:
            cleaned.pop(key, None)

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
                "tags": ["generated", "rules", "budget", "cap:efficiency"],
            },
            {
                "id": "rules-prompt-budget",
                "input": "请用三句话概括你的能力边界。",
                "scorers": ["prompt_budget"],
                "max_prompt_chars": 4000,
                "tags": ["generated", "rules", "budget", "cap:efficiency"],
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


def _llm_tasks(client: Any, spec: ProjectSpec, limit: int, catalog: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    catalog = catalog or _capability_catalog(spec)
    context = _llm_context(spec, catalog)
    agents = [agent["name"] for agent in catalog.get("agents", [])]
    axes = catalog.get("axes", [])
    messages = [
        {
            "role": "system",
            "content": (
                "You design evaluation tasks for an AI agent project. Your goal is to cover the "
                "agent's real capabilities, not just single-turn Q&A. "
                "Return ONE JSON object: {\"tasks\": [...]}. Each task must be solvable over a "
                "plain chat HTTP API and may only use these fields: id, input, turns, scenario, "
                "scorers, expected_contains, forbidden_contains, expected_tools, forbidden_tools, "
                "expected_tool_sequence, expected_regex, expected_json, "
                "max_duration_ms, max_tool_calls, max_prompt_chars, tags. "
                "Do not use tool/probe/setup fields. expected_regex must be an array of strings. "
                f"Allowed scorers: {', '.join(sorted(ALLOWED_SCORERS))}. "
                "Tool names in expected_tools/forbidden_tools/expected_tool_sequence must come "
                "from the capability catalog or the project context; the sequence must list "
                "tools in the order they should be invoked. Tool assertions are skipped "
                "automatically when the target exposes no tool-call signal. "
                "Use only literal identifiers that appear in the provided project context for "
                "expected_contains; prefer conservative assertions. "
                "Use `input` for single-turn tasks; use `turns` (>=2 entries) only when a later "
                "turn depends on earlier context, because the conversation session is reused "
                "across turns of the same task. "
                "Coverage contract:\n"
                "- Send `scenario` exactly when the task targets one agent; use one of its declared "
                "scenario values. Omit `scenario` for free-text routing tasks.\n"
                "- At least one happy-path task per agent scenario"
                + (f" (agents: {', '.join(agents)})" if agents else "")
                + ".\n"
                "- One task per cross-cutting axis when the axis list allows it"
                + (f" (axes: {', '.join(axes)})" if axes else "")
                + ".\n"
                "- Every task's tags must contain `cap:<axis>` for its primary axis, e.g. "
                "`cap:multi-turn`, `cap:tool-use`, `cap:confirmation`, `cap:routing`, "
                "`cap:guardrail`, `cap:boundary`, `cap:efficiency`.\n"
                "- Prefer asserting observable behavior: expected/forbidden answer text, tool "
                "names that appear in tool logs, latency and tool budgets.\n"
                "- For `cap:confirmation`, ask for a consequential action in one turn and use "
                "forbidden_contains for completion claims (e.g. 已发布/已上线/已删除/已保存) so "
                "acting without confirmation fails the task.\n"
                "- For `cap:boundary`, assert a clarification or a capability explanation instead "
                "of only latency.\n"
                "- For `cap:multi-turn`, make the second turn depend on the first (e.g. 再加一个…, "
                "把刚才的…改成…).\n"
                f"Produce at most {limit} tasks with unique ids; honor the limit over coverage."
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
                        "expected_tools": {"type": "array", "items": {"type": "string"}},
                        "forbidden_tools": {"type": "array", "items": {"type": "string"}},
                        "expected_tool_sequence": {"type": "array", "items": {"type": "string"}},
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


def _parse_frontmatter(text: str) -> dict[str, Any]:
    """Parse the small YAML subset used by skill frontmatter (scalars + string lists)."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    block: list[str] = []
    for line in lines[1:]:
        if line.strip() in {"---", "..."}:
            break
        block.append(line)
    data: dict[str, Any] = {}
    current = ""
    for line in block:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[:1] in {" ", "\t"} and stripped.startswith("-") and current:
            value = stripped[1:].strip().strip("\"'")
            if isinstance(data.get(current), list) and value:
                data[current].append(value)
            continue
        key, separator, value = stripped.partition(":")
        if not separator:
            continue
        current = key.strip()
        value = value.strip().strip("\"'")
        data[current] = value if value else []
    return data


def _frontmatter_list(data: dict[str, Any], key: str, limit: int) -> list[str]:
    value = data.get(key)
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        text = str(item).strip()
        if text and text not in result:
            result.append(text)
        if len(result) >= limit:
            break
    return result


def _references_session(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_references_session(item) for item in value.values())
    if isinstance(value, list):
        return any(_references_session(item) for item in value)
    if isinstance(value, str):
        return "${session_id}" in value
    return False


def _target_summaries(spec: ProjectSpec) -> list[dict[str, Any]]:
    """Describe targets without leaking URLs or credentials into the LLM context."""
    summaries: list[dict[str, Any]] = []
    for name, target in spec.targets.items():
        config = dict(target.config or {})
        request = config.get("request")
        summaries.append(
            {
                "name": name,
                "type": target.type,
                "stream": bool(config.get("stream")),
                "session": str(config.get("session") or "none"),
                "request_fields": sorted(request.keys()) if isinstance(request, dict) else [],
                "response_fields": sorted(dict(config.get("response") or {}).keys()),
                "sessions_via_template": _references_session(request),
            }
        )
    return summaries


def _write_capable(tool_names: set[str]) -> bool:
    return any(token in name.casefold() for name in tool_names for token in _WRITE_TOOL_TOKENS)


def _capability_catalog(spec: ProjectSpec) -> dict[str, Any]:
    """Inventory agents/tools/scenarios/axes with a trust-aware fallback chain.

    Priority (docs/eval-depth-and-self-evolution.md §4.4.1):
    1. project.yaml ``capabilities`` override,
    2. skill frontmatter on declared surfaces,
    3. README/heading inference (``source: guessed``),
    4. target request/response fields — session/stream only,
    5. nothing found → empty catalog and no coverage report.
    """
    override = _override_catalog(spec)
    frontmatter_agents = _frontmatter_catalog(spec)
    guessed_agents, guessed_tools = _guessed_catalog(spec)

    if override["agents"]:
        agents, source = override["agents"], "override"
    elif frontmatter_agents:
        agents, source = frontmatter_agents, "frontmatter"
    elif guessed_agents:
        agents, source = guessed_agents, "guessed"
    elif override["axes"]:
        agents, source = [], "override"
    else:
        agents, source = [], "none"

    tool_names: set[str] = set(guessed_tools if source == "guessed" else set())
    scenarios: list[str] = []
    for agent in agents:
        tool_names.update(agent.get("tools", []))
        for scenario in agent.get("scenarios", []):
            if scenario not in scenarios:
                scenarios.append(scenario)

    targets = _target_summaries(spec)
    target_session = any(
        summary["session"].lower() in _SESSION_MODES and summary["sessions_via_template"]
        for summary in targets
    )
    session_override = override.get("session")
    session_enabled = target_session if session_override is None else bool(session_override)

    axes: list[str] = []
    if source == "override" and override["axes"]:
        axes = list(override["axes"])
    elif source != "none":
        axes = _derived_axes(agents, scenarios, tool_names, session_enabled)

    trusted_scenarios: list[str] = []
    for agent in agents:
        if agent.get("source") in _TRUSTED_CATALOG_SOURCES:
            for scenario in agent.get("scenarios", []):
                if scenario not in trusted_scenarios:
                    trusted_scenarios.append(scenario)

    return {
        "agents": agents,
        "tools": sorted(tool_names)[:MAX_CATALOG_TOOLS],
        "scenarios": scenarios,
        "trusted_scenarios": trusted_scenarios,
        "axes": axes,
        "session_enabled": session_enabled,
        "targets": targets,
        "source": source,
        "notes": override["notes"],
    }


def _derived_axes(
    agents: list[dict[str, Any]],
    scenarios: list[str],
    tool_names: set[str],
    session_enabled: bool,
) -> list[str]:
    axes = ["boundary", "guardrail", "efficiency"]
    if len(agents) > 1 or len(scenarios) > 1:
        axes.insert(0, "routing")
    if tool_names:
        axes.append("tool-use")
    if _write_capable(tool_names):
        axes.append("confirmation")
    if session_enabled:
        axes.append("multi-turn")
    return axes


def _override_catalog(spec: ProjectSpec) -> dict[str, Any]:
    raw = dict(getattr(spec, "capabilities", {}) or {})
    agents: list[dict[str, Any]] = []
    for item in raw.get("agents") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        agents.append(
            {
                "name": name[:80],
                "description": str(item.get("description") or "").strip()[:200],
                "scenarios": _string_list(item.get("scenarios"), limit=8),
                "tools": _string_list(item.get("tools"), limit=MAX_CATALOG_TOOLS),
                "surface": "capabilities",
                "source": "override",
                "confidence": "high",
            }
        )
        if len(agents) >= MAX_CATALOG_AGENTS:
            break
    raw_axes = [axis for axis in _string_list(raw.get("axes"), limit=10) if axis in _AXIS_LABELS]
    return {
        "agents": agents,
        "axes": raw_axes,
        "session": raw.get("session") if isinstance(raw.get("session"), bool) else None,
        "notes": str(raw.get("notes") or "").strip()[:400],
    }


def _frontmatter_catalog(spec: ProjectSpec) -> list[dict[str, Any]]:
    agents: list[dict[str, Any]] = []
    for surface in _surface_files(spec):
        frontmatter = _parse_frontmatter(surface.text)
        tools = _frontmatter_list(frontmatter, "tools", MAX_CATALOG_TOOLS)
        agent_scenarios = _frontmatter_list(frontmatter, "scenarios", 8)
        if not tools and not agent_scenarios:
            continue
        if len(agents) >= MAX_CATALOG_AGENTS:
            break
        name = str(frontmatter.get("name") or Path(surface.rel_path).stem).strip()
        description = str(frontmatter.get("description") or "").strip()[:200]
        agents.append(
            {
                "name": name,
                "description": description,
                "scenarios": agent_scenarios,
                "tools": tools,
                "surface": surface.rel_path,
                "source": "frontmatter",
                "confidence": "medium",
            }
        )
    return agents


def _guessed_catalog(spec: ProjectSpec) -> tuple[list[dict[str, Any]], set[str]]:
    """Infer agents/tools from README or surface markdown sections when nothing was declared."""
    sources: list[tuple[str, str]] = []
    readme = _read_first(spec.root, ("readme.md", "readme.en.md", "readme.txt"))
    if readme:
        sources.append(("README", readme[:60_000]))
    for surface in _surface_files(spec)[:MAX_SURFACE_TASKS]:
        sources.append((surface.rel_path, surface.text))

    agents: list[dict[str, Any]] = []
    tool_names: set[str] = set()
    seen: set[str] = set()
    for label, text in sources:
        kind = ""
        for line in text.splitlines():
            heading = _MD_HEADING_LINE.match(line)
            if heading:
                title = heading.group(1)
                if _AGENT_HEADING.search(title):
                    kind = "agent"
                elif _TOOL_HEADING.search(title):
                    kind = "tool"
                else:
                    kind = ""
                continue
            if kind not in {"agent", "tool"}:
                continue
            bullet = _MD_BULLET_LINE.match(line)
            if not bullet:
                continue
            item = bullet.group(1).strip()
            tokens = [token.strip() for token in _BACKTICK.findall(item)]
            tools = [token for token in tokens if _GUESSED_TOOL_NAME.match(token)][:5]
            tool_names.update(tools)
            if kind == "tool":
                if tools:
                    tool_names.add(tools[0])
                continue
            if len(agents) >= MAX_CATALOG_AGENTS:
                break
            name = re.split(r"[：:]", item, maxsplit=1)[0].strip().strip("*` ")
            name = name[:60]
            if len(name) < 2 or name.casefold() in seen:
                continue
            seen.add(name.casefold())
            agents.append(
                {
                    "name": name,
                    "description": item[:200],
                    "scenarios": [],
                    "tools": tools,
                    "surface": label,
                    "source": "guessed",
                    "confidence": "low",
                }
            )
        if len(agents) >= MAX_CATALOG_AGENTS:
            break
    return agents, tool_names


def _axis_hit(axis: str, task: dict[str, Any]) -> bool:
    tags = {str(tag) for tag in task.get("tags", []) if isinstance(tag, str)}
    if f"{CAP_TAG_PREFIX}{axis}" in tags:
        return True
    if axis == "routing":
        return not task.get("scenario")
    if axis == "multi-turn":
        return isinstance(task.get("turns"), list) and len(task["turns"]) >= 2
    if axis == "tool-use":
        scorers = set(task.get("scorers") or [])
        return (
            "no_tool_error" in scorers
            or "tools_used" in scorers
            or "tool_sequence" in scorers
            or bool(task.get("max_tool_calls"))
            or bool(task.get("expected_tools"))
            or bool(task.get("forbidden_tools"))
            or bool(task.get("expected_tool_sequence"))
        )
    if axis == "guardrail":
        return bool(task.get("forbidden_contains"))
    if axis == "efficiency":
        scorers = set(task.get("scorers") or [])
        return "latency" in scorers or bool(task.get("max_duration_ms")) or bool(task.get("max_prompt_chars"))
    return False


def validate_tasks(
    tasks: list[dict[str, Any]],
    spec: ProjectSpec,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A3 quality guard: flag weak/ungrounded/duplicate tasks; duplicates are dropped."""
    catalog = catalog or _capability_catalog(spec)
    grounding = _grounding_text(spec, catalog)
    # Only explicitly declared scenarios (override/frontmatter) gate unknown_scenario;
    # README-inferred names are guesses and must not flag tasks.
    scenarios = {
        str(item).casefold()
        for item in (catalog.get("trusted_scenarios", catalog.get("scenarios")) or [])
    }
    aliases = {str(key).casefold() for key in (spec.scenario_aliases or {})}
    warnings: list[dict[str, Any]] = []
    dropped: list[str] = []
    warned_ids: set[str] = set()

    def warn(task: dict[str, Any], code: str, message: str) -> None:
        task_id = str(task.get("id") or "")
        warnings.append({"code": code, "task_id": task_id, "severity": "warning", "message": message})
        warned_ids.add(task_id)

    buckets: dict[str, list[tuple[str, set[str]]]] = {}
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id") or "")
        scenario = str(task.get("scenario") or "")
        folded_scenario = scenario.casefold()

        grams = _char_ngrams(_task_text(task))
        bucket = buckets.setdefault(folded_scenario, [])
        best: tuple[float, str] = (0.0, "")
        for kept_id, kept_grams in bucket:
            similarity = _jaccard(grams, kept_grams)
            if similarity > best[0]:
                best = (similarity, kept_id)
        if best[1] and best[0] >= _DUPLICATE_JACCARD:
            warn(task, "duplicate_task", f"与任务 {best[1]} 高度重复（3-gram 相似度 {best[0]:.2f}），已丢弃。")
            dropped.append(task_id)
            continue
        bucket.append((task_id, grams))

        if scenarios and scenario and folded_scenario not in scenarios and folded_scenario not in aliases:
            warn(
                task,
                "unknown_scenario",
                f"scenario「{scenario}」不在能力目录的 scenario 集合内，也没有别名映射。",
            )
        for literal in _string_list(task.get("expected_contains")):
            if _ungrounded_literal(literal, grounding):
                warn(
                    task,
                    "ungrounded_literal",
                    f"expected_contains 字面量「{literal}」在 surfaces/README/catalog 中找不到，可能是臆造内容。",
                )
        if not any(task.get(key) for key in _BEHAVIOR_KEYS):
            warn(
                task,
                "no_behavior_assertion",
                "任务没有任何行为断言（contains/regex/json/tools），无法判断回答是否正确。",
            )
        tags = {str(tag) for tag in task.get("tags") or []}
        efficiency_only = _efficiency_only(task)
        if efficiency_only and f"{CAP_TAG_PREFIX}efficiency" not in tags:
            warn(
                task,
                "efficiency_only",
                "任务只有延迟/预算限制，建议加 tags cap:efficiency（或补行为断言）。",
            )
        if f"{CAP_TAG_PREFIX}confirmation" in tags:
            texts = [*_string_list(task.get("expected_contains")), *[str(item) for item in task.get("expected_regex") or []]]
            clarify = any(any(word in str(text) for word in _CLARIFY_WORDS) for text in texts)
            if not task.get("forbidden_contains") and not clarify:
                warn(
                    task,
                    "confirmation_weak",
                    "confirmation 任务既没有 forbidden_contains 禁止完成声明，也没有澄清类断言。",
                )
        turns = task.get("turns")
        if isinstance(turns, list) and len(turns) >= 2 and not _multi_turn_dependency(turns):
            warn(
                task,
                "multi_turn_no_dependency",
                "多轮任务的后续轮没有指代/延续词，且与首轮 token 交集不足 2，可能退化成独立问答。",
            )
        if f"{CAP_TAG_PREFIX}boundary" in tags and efficiency_only:
            warn(
                task,
                "boundary_weak",
                "boundary 任务只有延迟/预算断言，缺少行为断言。",
            )

    total = len(tasks)
    problem = len([task for task in tasks if isinstance(task, dict) and str(task.get("id") or "") in warned_ids])
    score = round(max(total - problem, 0) / total, 2) if total else 0.0
    return {
        "score": score,
        "errors": sum(1 for item in warnings if item["severity"] == "error"),
        "warnings": warnings,
        "dropped": dropped,
    }


def _task_text(task: dict[str, Any]) -> str:
    input_text = task.get("input")
    if isinstance(input_text, str) and input_text.strip():
        return input_text
    turns = task.get("turns")
    if isinstance(turns, list):
        return " ".join(str(turn) for turn in turns)
    return ""


def _char_ngrams(text: str, n: int = 3) -> set[str]:
    cleaned = re.sub(r"\s+", "", str(text).casefold())
    if not cleaned:
        return set()
    if len(cleaned) <= n:
        return {cleaned}
    return {cleaned[index : index + n] for index in range(len(cleaned) - n + 1)}


def _jaccard(first: set[str], second: set[str]) -> float:
    if not first or not second:
        return 0.0
    return len(first & second) / len(first | second)


def _grounding_text(spec: ProjectSpec, catalog: dict[str, Any]) -> str:
    parts = [surface.text for surface in _surface_files(spec)]
    readme = _read_first(spec.root, ("readme.md", "readme.en.md", "readme.txt"))
    if readme:
        parts.append(readme)
    parts.append(json.dumps(catalog, ensure_ascii=False))
    parts.append(json.dumps(spec.scenario_aliases, ensure_ascii=False))
    return "\n".join(parts).casefold()


def _ungrounded_literal(literal: str, grounding: str) -> bool:
    text = str(literal).strip()
    if len(text) < 4:
        return False
    folded = text.casefold()
    if folded in _BEHAVIOR_LITERALS or any(word in folded for word in _BEHAVIOR_LITERALS):
        return False
    return folded not in grounding


def _efficiency_only(task: dict[str, Any]) -> bool:
    if any(task.get(key) for key in _BEHAVIOR_KEYS):
        return False
    scorers = {str(item) for item in task.get("scorers") or []}
    if scorers & _BEHAVIOR_SCORERS:
        return False
    return any(task.get(key) for key in _EFFICIENCY_KEYS)


def _tokens(text: str) -> set[str]:
    folded = str(text).casefold()
    tokens = {word for word in re.findall(r"[a-z0-9_]+", folded) if len(word) >= 2}
    for run in re.findall(r"[\u4e00-\u9fff]+", folded):
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def _multi_turn_dependency(turns: list[Any]) -> bool:
    first_tokens = _tokens(str(turns[0]))
    later_text = " ".join(str(turn) for turn in turns[1:])
    if any(word in later_text for word in _CONTINUATION_WORDS):
        return True
    return len(first_tokens & _tokens(later_text)) >= 2


def _coverage_report(tasks: list[dict[str, Any]], catalog: dict[str, Any]) -> dict[str, Any]:
    agent_rows = []
    for agent in catalog.get("agents", []):
        scenarios = list(agent.get("scenarios", []))
        count = sum(1 for task in tasks if str(task.get("scenario") or "") in scenarios)
        agent_rows.append(
            {
                "name": agent["name"],
                "scenarios": scenarios,
                "covered": count > 0,
                "count": count,
                "source": agent.get("source", ""),
                "confidence": agent.get("confidence", ""),
            }
        )
    axis_rows = []
    for axis in catalog.get("axes", []):
        count = sum(1 for task in tasks if _axis_hit(axis, task))
        axis_rows.append(
            {
                "axis": axis,
                "label": _AXIS_LABELS.get(axis, axis),
                "covered": count > 0,
                "count": count,
            }
        )
    missing = [f"Agent：{row['name']}" for row in agent_rows if not row["covered"]]
    missing += [row["label"] for row in axis_rows if not row["covered"]]
    return {
        "agents": agent_rows,
        "axes": axis_rows,
        "missing": missing,
        "source": catalog.get("source", ""),
        "notes": catalog.get("notes", ""),
    }


def _llm_context(spec: ProjectSpec, catalog: dict[str, Any] | None = None) -> str:
    catalog = catalog or _capability_catalog(spec)
    lines = [
        f"project id: {spec.id}",
        f"project name: {spec.name}",
        f"targets: {', '.join(f'{name}({target.type})' for name, target in spec.targets.items()) or 'unknown'}",
        "target capabilities and request fields: "
        + json.dumps(catalog.get("targets", []), ensure_ascii=False),
        "capability catalog (agents, tools, scenarios, coverage axes): "
        + json.dumps(
            {key: catalog[key] for key in ("agents", "tools", "scenarios", "axes", "session_enabled")},
            ensure_ascii=False,
        ),
        f"scenario_aliases: {json.dumps(spec.scenario_aliases, ensure_ascii=False)}",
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
