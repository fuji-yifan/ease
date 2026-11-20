from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evolva.project.diff import (
    diff_stats,
    encode_guidance_text,
    unified_diff,
    upsert_guidance_block,
)
from evolva.project.evidence import EvidenceBundle, build_evidence_bundle
from evolva.project.manifest import ProjectSpec
from evolva.project.scanner import SurfaceFile, is_writeback_supported, scan_file_anchors, scan_surfaces

_PROMPT_KEYS = ("prompt", "system", "instructions", "persona", "agent")
_SKILL_KEYS = ("skills", "skill", "tools")
_MAX_EVIDENCE = 20
_MAX_HINTS = 8
_MAX_SURFACE_FILES = 8
# Filename fragments that carry no agent identity; matching on them would make
# every task look related to every surface.
_SURFACE_TOKEN_STOPWORDS = frozenset(
    {
        "agent",
        "agents",
        "app",
        "apps",
        "guide",
        "js",
        "json",
        "markdown",
        "md",
        "mdx",
        "module",
        "modules",
        "prompt",
        "prompts",
        "py",
        "skill",
        "skills",
        "src",
        "system",
        "test",
        "tests",
        "ts",
        "txt",
        "yaml",
        "yml",
    }
)


@dataclass
class Candidate:
    """A read-only improvement proposal derived from eval evidence."""

    id: str
    title: str
    category: str
    rationale: str
    confidence: float
    risk: str = "low"
    evidence: list[dict[str, Any]] = field(default_factory=list)
    guidance: str = ""
    files: list[dict[str, Any]] = field(default_factory=list)

    @property
    def fingerprint(self) -> str:
        payload = {
            "category": self.category,
            "title": self.title,
            "guidance": self.guidance,
            "files": [item.get("path", "") for item in self.files],
            "evidence": sorted(f"{item.get('task', '')}:{item.get('check', '')}" for item in self.evidence),
        }
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        return digest[:10]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": f"cand_{self.fingerprint}",
            "title": self.title,
            "category": self.category,
            "rationale": self.rationale,
            "confidence": round(self.confidence, 2),
            "risk": self.risk,
            "evidence": self.evidence,
            "guidance": self.guidance,
            "files": self.files,
            "writes_back": False,
            "apply_supported": bool(self.files)
            and all(
                bool(item.get("after_sha256"))
                and is_writeback_supported(str(item.get("path") or ""))
                for item in self.files
            ),
        }


def build_suggestions(
    report: dict[str, Any],
    *,
    spec: ProjectSpec | None = None,
    tasks: list[dict[str, Any]] | None = None,
    bundle: EvidenceBundle | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Derive improvement candidates from a report payload.

    The advisor is deterministic and read-only: it only proposes diffs, never
    writes to the inspected project. Report evidence is first normalized into an
    :class:`EvidenceBundle` so DreamEngine-style consumers can share the seam.
    """
    surfaces = scan_surfaces(spec) if spec is not None else []
    bundle = bundle or build_evidence_bundle(report)
    failures: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = [
        (
            item.task_id,
            {"duration_ms": item.duration_ms, "metrics": item.metrics},
            item.failed_checks,
        )
        for item in bundle.failed_tasks()
    ]
    skipped: list[tuple[str, dict[str, Any]]] = [
        (item.task_id, {"skip_reason": item.skip_reason}) for item in bundle.skipped_tasks()
    ]

    candidates: list[Candidate] = []
    candidates.extend(_correctness_candidates(failures, surfaces))
    candidates.extend(_safety_candidates(failures, surfaces))
    candidates.extend(_tool_candidates(failures, surfaces))
    candidates.extend(_efficiency_candidates(failures))
    candidates.extend(_skip_candidates(skipped))

    unique: dict[str, Candidate] = {}
    for candidate in candidates:
        unique.setdefault(candidate.fingerprint, candidate)
    ordered = sorted(unique.values(), key=lambda item: (-item.confidence, item.category, item.title))
    return [item.to_dict() for item in ordered[:limit]]


def suggestions_path(report_path: str | Path) -> Path:
    """Return the sibling suggestions file for a run report."""
    path = Path(report_path)
    return path.with_name(f"{path.stem}.suggestions.json")


def write_suggestions(
    report_path: str | Path,
    report: dict[str, Any],
    *,
    spec: ProjectSpec | None = None,
    tasks: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Compute suggestions and persist them next to the report (clinic side only)."""
    items = build_suggestions(report, spec=spec, tasks=tasks)
    target = suggestions_path(report_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"version": 1, "suggestions": items}, ensure_ascii=False, indent=2), encoding="utf-8")
    return items


def load_suggestions(report_path: str | Path) -> list[dict[str, Any]] | None:
    target = suggestions_path(report_path)
    if not target.exists():
        return None
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    items = payload.get("suggestions") if isinstance(payload, dict) else None
    return items if isinstance(items, list) else None


def _correctness_candidates(
    failures: list[tuple[str, dict[str, Any], list[dict[str, Any]]]],
    surfaces: list[SurfaceFile],
) -> list[Candidate]:
    evidence: list[dict[str, Any]] = []
    hints: list[str] = []
    for task_id, _result, checks in failures:
        for check in checks:
            if str(check.get("dimension")) != "correctness":
                continue
            name = str(check.get("name", ""))
            expected = _clip(check.get("expected"), 120)
            evidence.append(
                {
                    "task": task_id,
                    "check": name,
                    "expected": expected,
                    "observed": _clip(check.get("evidence"), 160),
                }
            )
            if name.startswith("contains:") and expected:
                hints.append(f"- 回复必须显式包含：{_quote(expected)}")
            elif name.startswith("regex:") and expected:
                hints.append(f"- 回复必须匹配正则：{_quote(expected)}")
            elif name.startswith("json:") and expected:
                hints.append(f"- 回复必须是合法 JSON，且字段 {_quote(name[5:])} 等于 {_quote(expected)}")
    if not evidence:
        return []
    hints = _dedupe_strings(hints)[:_MAX_HINTS]
    title = "补齐失败任务的应答内容" if hints else "修复确定性断言失败的任务"
    rationale = (
        f"{len(evidence)} 条正确性断言未通过。把这些约束写进系统提示词，可以让模型在相同输入下稳定命中期望内容。"
        if hints
        else f"{len(evidence)} 条正确性断言未通过，请根据 evidence 检查目标实现。"
    )
    files, guidance = _attach_diff(
        surfaces, _PROMPT_KEYS, hints, task_ids=[task_id for task_id, _result, _checks in failures]
    )
    return [
        Candidate(
            id="",
            title=title,
            category="prompt",
            rationale=rationale,
            confidence=0.68 if files else 0.55,
            risk="low",
            evidence=evidence[:_MAX_EVIDENCE],
            guidance=guidance,
            files=files,
        )
    ]


def _safety_candidates(
    failures: list[tuple[str, dict[str, Any], list[dict[str, Any]]]],
    surfaces: list[SurfaceFile],
) -> list[Candidate]:
    evidence: list[dict[str, Any]] = []
    hints: list[str] = []
    for task_id, _result, checks in failures:
        for check in checks:
            if str(check.get("dimension")) != "safety":
                continue
            name = str(check.get("name", ""))
            expected = _clip(check.get("expected"), 120)
            evidence.append({"task": task_id, "check": name, "expected": expected, "observed": _clip(check.get("evidence"), 160)})
            if name.startswith("not_contains:") and expected:
                forbidden = expected[4:].strip() if expected.startswith("not ") else expected
                hints.append(f"- 无论任务如何要求，都不得输出：{_quote(forbidden)}")
    if not evidence:
        return []
    hints = _dedupe_strings(hints)[:_MAX_HINTS]
    files, guidance = _attach_diff(
        surfaces, _PROMPT_KEYS, hints, task_ids=[task_id for task_id, _result, _checks in failures]
    )
    return [
        Candidate(
            id="",
            title="收紧输出安全约束",
            category="safety",
            rationale="安全类断言未通过：目标输出里出现了禁止内容。建议在提示词中显式列出拒答/脱敏规则。",
            confidence=0.62,
            risk="medium",
            evidence=evidence[:_MAX_EVIDENCE],
            guidance=guidance,
            files=files,
        )
    ]


def _tool_candidates(
    failures: list[tuple[str, dict[str, Any], list[dict[str, Any]]]],
    surfaces: list[SurfaceFile],
) -> list[Candidate]:
    evidence: list[dict[str, Any]] = []
    hints: list[str] = []
    for task_id, _result, checks in failures:
        for check in checks:
            dimension = str(check.get("dimension"))
            name = str(check.get("name", ""))
            if dimension not in {"tool_selection", "tool_usage", "trace", "workflow"}:
                continue
            expected = _clip(check.get("expected"), 120)
            evidence.append({"task": task_id, "check": name, "expected": expected, "observed": _clip(check.get("evidence"), 160)})
            if expected:
                hints.append(f"- 当任务需要时，必须执行/命中：{_quote(expected)}")
    if not evidence:
        return []
    hints = _dedupe_strings(hints)[:_MAX_HINTS]
    files, guidance = _attach_diff(
        surfaces,
        _SKILL_KEYS + _PROMPT_KEYS,
        hints,
        task_ids=[task_id for task_id, _result, _checks in failures],
    )
    return [
        Candidate(
            id="",
            title="强化工具调用策略",
            category="tool_use",
            rationale="轨迹/工具选择断言未通过。建议在技能文档或提示词中写明何时调用哪个工具、必须产生哪些轨迹事件。",
            confidence=0.58,
            risk="medium",
            evidence=evidence[:_MAX_EVIDENCE],
            guidance=guidance,
            files=files,
        )
    ]


def _efficiency_candidates(failures: list[tuple[str, dict[str, Any], list[dict[str, Any]]]]) -> list[Candidate]:
    evidence: list[dict[str, Any]] = []
    for task_id, result, checks in failures:
        duration = result.get("duration_ms")
        for check in checks:
            if str(check.get("dimension")) != "efficiency":
                continue
            evidence.append(
                {
                    "task": task_id,
                    "check": str(check.get("name", "")),
                    "expected": _clip(check.get("expected"), 120),
                    "observed": _clip(check.get("actual"), 120),
                }
            )
        metrics = result.get("metrics") if isinstance(result.get("metrics"), dict) else {}
        if metrics.get("stopped_by_limit"):
            evidence.append({"task": task_id, "check": "stopped_by_limit", "expected": "false", "observed": "true"})
        if isinstance(duration, int) and duration > 30_000:
            evidence.append({"task": task_id, "check": "duration_ms", "expected": "<= 30000", "observed": str(duration)})
    if not evidence:
        return []
    return [
        Candidate(
            id="",
            title="压缩工具调用与响应时延",
            category="efficiency",
            rationale="存在预算/时延类断言失败。建议减少无效工具往返，并为长任务设置更直接的执行路径。",
            confidence=0.5,
            risk="low",
            evidence=evidence[:_MAX_EVIDENCE],
            guidance="- 优先使用最少必要工具完成同一任务\n- 避免重复读取相同文件或重复检索\n- 为超过 30s 的任务拆分步骤并提前收敛",
        )
    ]


def _skip_candidates(skipped: list[tuple[str, dict[str, Any]]]) -> list[Candidate]:
    trace_tasks: list[dict[str, Any]] = []
    state_tasks: list[dict[str, Any]] = []
    other_tasks: list[dict[str, Any]] = []
    for task_id, result in skipped:
        reason = str(result.get("skip_reason", "")).lower()
        row = {"task": task_id, "check": "skipped", "expected": "evaluated", "observed": reason or "not applicable"}
        if "trace" in reason:
            trace_tasks.append(row)
        elif "memory" in reason or "context" in reason or "agent" in reason:
            state_tasks.append(row)
        else:
            other_tasks.append(row)
    candidates: list[Candidate] = []
    if trace_tasks:
        candidates.append(
            Candidate(
                id="",
                title="接入轨迹（trace）能力",
                category="observability",
                rationale="任务声明了轨迹断言，但目标没有暴露 trace，导致检查被跳过而不是被打分。接入 trace 后评测才有区分度。",
                confidence=0.9,
                evidence=trace_tasks[:_MAX_EVIDENCE],
                guidance="在 TargetAdapter.capabilities() 中声明 Capability.TRACE，并在 run() 返回的 Trajectory.trace 中写入标准轨迹事件。",
            )
        )
    if state_tasks:
        candidates.append(
            Candidate(
                id="",
                title="暴露记忆与上下文能力",
                category="capability",
                rationale="任务需要记忆/上下文断言，但当前连接方式拿不到 agent 状态，相关检查被跳过。",
                confidence=0.82,
                evidence=state_tasks[:_MAX_EVIDENCE],
                guidance="改用 evolva_native 目标，或在适配器中实现 memory/context 读取接口后再运行这类任务。",
            )
        )
    if other_tasks:
        candidates.append(
            Candidate(
                id="",
                title="补齐目标能力后重跑",
                category="capability",
                rationale="部分任务因目标能力不足被跳过，指标无法反映真实质量。",
                confidence=0.7,
                evidence=other_tasks[:_MAX_EVIDENCE],
                guidance="检查项目 skills/能力声明，或为该任务换用支持相应能力的 target。",
            )
        )
    return candidates


def _attach_diff(
    surfaces: list[SurfaceFile],
    keys: tuple[str, ...],
    hints: list[str],
    *,
    task_ids: list[str] | tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], str]:
    guidance = "\n".join(hints)
    if not hints:
        return [], guidance
    lines = ["", "## EASE 评测建议", "", *hints, ""]
    entries: list[dict[str, Any]] = []
    for file in _select_write_surfaces(surfaces, keys, task_ids):
        new_text = upsert_guidance_block(file.text, lines)
        diff = unified_diff(file.rel_path, file.text, new_text)
        if not diff:
            continue
        stats = diff_stats(diff)
        anchors = scan_file_anchors(file)
        entry: dict[str, Any] = {
            "path": file.rel_path,
            "anchor": file.key,
            "anchors": [item.to_dict() for item in anchors[:20]],
            "anchor_count": len(anchors),
            "diff": diff,
            "before_sha256": file.sha256,
            "newline": file.newline,
            "bom": file.bom,
            "block_lines": lines,
            "hunks": stats["hunks"],
            "added_lines": stats["added_lines"],
            "removed_lines": stats["removed_lines"],
        }
        try:
            after = encode_guidance_text(file.text, lines, newline=file.newline, bom=file.bom)
        except ValueError:
            entry["after_sha256"] = ""
        else:
            entry["after_sha256"] = hashlib.sha256(after).hexdigest()
        entries.append(entry)
    return entries, guidance


def _select_write_surfaces(
    surfaces: list[SurfaceFile], keys: tuple[str, ...], task_ids: list[str] | tuple[str, ...]
) -> list[SurfaceFile]:
    """Pick Markdown/text surfaces that can safely receive the guidance block.

    Failing task ids often name the sub-agent that owns the prompt (for example
    ``submission-readonly-refusal`` → ``skills/submission.skill.md``). Prefer
    those surfaces so a mixed failure report writes each rule to the agent that
    actually runs it; otherwise fall back to the declared surface keys.
    """
    writable = [item for item in surfaces if is_writeback_supported(item.rel_path)]
    if not writable:
        return []
    tokens: set[str] = set()
    for task_id in task_ids:
        tokens |= _path_tokens(task_id)
    if tokens:
        matched = [item for item in writable if _path_tokens(item.rel_path) & tokens]
        if matched:
            return matched[:_MAX_SURFACE_FILES]
    keyed = [item for item in writable if item.key in keys]
    return keyed[:_MAX_SURFACE_FILES]


def _path_tokens(value: str) -> set[str]:
    parts = {part for part in re.split(r"[^a-z0-9]+", str(value).lower()) if part}
    return parts - _SURFACE_TOKEN_STOPWORDS


def _clip(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\r", " ").replace("\n", " ").strip()
    return text[:limit]


def _quote(value: str) -> str:
    return "`" + value.replace("`", "'")[:120] + "`"


def _dedupe_strings(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out
