from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from statistics import pstdev
from typing import Any, cast

from evolva.agent.context import ContextKind
from evolva.agent.core import EvolvaAgent
from evolva.config import AgentConfig
from evolva.connectors.base import RunRequest, TargetAdapter, Trajectory
from evolva.connectors.evolva_native import EvolvaTargetAdapter
from evolva.eval.scorers import ScoreReport, ScorerContext, ScorerRegistry, build_default_registry


@dataclass
class EvalResult:
    id: str
    passed: bool
    score: float
    checks: dict[str, bool]
    answer: str
    score_report: dict[str, Any] = field(default_factory=dict)
    tool_logs: list[str] = field(default_factory=list)
    duration_ms: int = 0
    model: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    estimated_cost_usd: float = 0.0
    metrics: dict[str, Any] = field(default_factory=dict)
    skipped: bool = False
    skip_reason: str = ""
    tags: list[str] = field(default_factory=list)
    trials: list[dict[str, Any]] = field(default_factory=list)
    trial_passed: int = 0
    trial_total: int = 0
    flaky: bool = False


def combine_trial_results(trials: list[EvalResult]) -> EvalResult:
    """Collapse repeated executions of one task into a single logical result.

    The task passes only when every trial passed; evidence keeps the first
    failing trial so suggestions see the unstable assertion rather than the
    last (possibly passing) run.
    """
    if not trials:
        raise ValueError("no trial results to combine")
    if len(trials) == 1:
        return trials[0]
    scored = [item for item in trials if not item.skipped]
    passed_count = sum(1 for item in trials if item.passed and not item.skipped)
    skipped_all = not scored
    first_failure = next((item for item in scored if not item.passed), None)
    evidence = first_failure or (scored[0] if scored else trials[0])
    scores = [item.score for item in scored]
    score_avg = sum(scores) / len(scores) if scores else 0.0
    score_std = pstdev(scores) if len(scores) > 1 else 0.0
    flaky = 0 < passed_count < len(scored) if scored else False
    usage: dict[str, Any] = {}
    for item in trials:
        for key, value in item.usage.items():
            if isinstance(value, (int, float)) and isinstance(usage.get(key), (int, float)):
                usage[key] += value
            else:
                usage[key] = value
    metrics = dict(evidence.metrics)
    metrics.update(
        {
            "task_success": passed_count == len(scored) and bool(scored),
            "trials": len(trials),
            "trial_pass_rate": round(passed_count / len(trials), 4),
            "score_std": round(score_std, 4),
            "flaky": flaky,
        }
    )
    return EvalResult(
        id=evidence.id,
        passed=passed_count == len(scored) and bool(scored),
        score=round(score_avg, 4),
        checks=dict(evidence.checks),
        answer=evidence.answer,
        score_report=dict(evidence.score_report),
        tool_logs=list(evidence.tool_logs),
        duration_ms=sum(item.duration_ms for item in trials),
        model=evidence.model,
        usage=usage,
        estimated_cost_usd=sum(item.estimated_cost_usd for item in trials),
        metrics=metrics,
        skipped=skipped_all,
        skip_reason=evidence.skip_reason if skipped_all else "",
        tags=list(evidence.tags),
        trials=[] if skipped_all else [
            {
                "passed": item.passed,
                "score": item.score,
                "duration_ms": item.duration_ms,
                "skipped": item.skipped,
                "metrics": dict(item.metrics),
            }
            for item in trials
        ],
        trial_passed=0 if skipped_all else passed_count,
        trial_total=0 if skipped_all else len(trials),
        flaky=flaky,
    )


@dataclass
class EvalGateResult:
    """Result of comparing an eval run with local quality gates and baselines."""

    ok: bool
    current: dict[str, Any]
    baseline: dict[str, Any] | None = None
    messages: list[str] = field(default_factory=list)
    regressions: list[str] = field(default_factory=list)
    pass_rate: float = 0.0
    thresholds: dict[str, Any] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    tag_mode: str = "any"
    baseline_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "pass_rate": self.pass_rate,
            "messages": list(self.messages),
            "regressions": list(self.regressions),
            "thresholds": dict(self.thresholds),
            "tags": list(self.tags),
            "tag_mode": self.tag_mode,
            "baseline": self.baseline_path,
        }


_TOOL_LOG_NAME = re.compile(r"TOOL\s+([\w_.-]+)")


def _invoked_from_logs(logs: list[str]) -> list[str]:
    names: list[str] = []
    for log in logs:
        match = _TOOL_LOG_NAME.search(str(log))
        if match:
            names.append(match.group(1))
    return names


def _tool_call_names(calls: list[Any]) -> list[str]:
    """Normalize tool calls from tracked adapters (flat, OpenAI or MCP shape)."""
    names: list[str] = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        name = call.get("name") or call.get("tool")
        if not name and isinstance(call.get("function"), dict):
            name = call["function"].get("name")
        text = str(name).strip() if name else ""
        if text:
            names.append(text)
    return names


def _last_turn_chars(task: dict[str, Any]) -> int:
    turns = task.get("turns")
    if isinstance(turns, list) and turns:
        return len(str(turns[-1]))
    return len(str(task.get("input", "")))


def _task_tags(task: dict[str, Any]) -> list[str]:
    raw = task.get("tags")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if str(item).strip()]


def _filter_results_by_tags(
    results: list[EvalResult], tags: list[str] | None, tag_mode: str
) -> list[EvalResult]:
    wanted = [str(tag) for tag in (tags or []) if str(tag).strip()]
    if not wanted:
        return results
    if tag_mode == "all":
        return [result for result in results if set(wanted).issubset(set(result.tags))]
    return [result for result in results if set(wanted) & set(result.tags)]


class EvalHarness:
    """Small stdlib eval harness for agent regression baselines."""

    def __init__(
        self,
        config: AgentConfig | None = None,
        *,
        assume_yes: bool = True,
        scorer_registry: ScorerRegistry | None = None,
        require_llm: bool = False,
        target: TargetAdapter | None = None,
    ):
        self.config = config or AgentConfig()
        if target is None:
            agent = EvolvaAgent(self.config, assume_yes=assume_yes)
            self.agent = agent
            self.target: TargetAdapter = EvolvaTargetAdapter(self.config, agent=agent)
        else:
            self.target = target
            self.agent = getattr(target, "agent", None)
        if require_llm and self.agent is not None and not self.agent.llm.available:
            raise RuntimeError("Live eval requires a configured LLM provider")
        self.scorers = scorer_registry or build_default_registry()
        self.results_dir = self.config.eval_results_dir
        self.results_dir.mkdir(parents=True, exist_ok=True)

    def run_file(self, tasks_path: Path) -> list[EvalResult]:
        results: list[EvalResult] = []
        with tasks_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                task = json.loads(line)
                results.append(self.run_task(task))
        self.write_report(results, tasks_path.stem)
        return results

    def run_task(self, task: dict[str, Any]) -> EvalResult:
        started = time.time()
        if self.agent is None and any(key in task for key in ("setup_rag", "setup_memory", "setup_context")):
            return self._skipped_result(task, started, "target does not support setup injection")
        if self.agent is not None:
            self.agent.last_llm_usage = {}
        self._prepare_task(task)
        trace_run_id = ""
        trace: dict[str, Any] | None = None
        usage: dict[str, Any] = {}
        model = self.config.model if self.agent is not None and self.agent.llm.available else "rule-mode"
        metrics: dict[str, Any] = {
            "selected_tools": [],
            "selected_tools_available": False,
            "invoked_tools": [],
            "invoked_tools_available": False,
            "prompt_chars": 0,
            "tool_call_count": 0,
        }
        if self.agent is None:
            if "tool" in task or "probe" in task:
                return self._skipped_result(task, started, "target does not support tool/probe execution")
            tool_logs, last = self._run_target_turns(task)
            answer = last.answer if last is not None else ""
            trace_run_id = last.trace_run_id if last is not None else ""
            trace = last.trace if last is not None else None
            usage = dict(last.usage) if last is not None else {}
            if last is not None and last.model:
                model = last.model
            ease_meta = dict((last.raw or {}).get("_ease") or {}) if last is not None else {}
            invoked_tools = _tool_call_names(last.tool_calls if last is not None else [])
            reported_available = ease_meta.get("tool_calls_available")
            metrics.update(
                {
                    "tool_call_count": len(last.tool_calls) if last is not None else len(tool_logs),
                    "failed_tool_count": len(last.failed_tools) if last is not None else 0,
                    "stopped_by_limit": bool(last.stopped_by_limit) if last is not None else False,
                    "target_protocol": self.target.capabilities().protocol,
                    "invoked_tools": invoked_tools,
                    # Adapters that never report availability are assumed
                    # capable when they did return calls (for example MCP).
                    "invoked_tools_available": (
                        bool(invoked_tools) if reported_available is None else bool(reported_available)
                    ),
                    "prompt_chars": int(ease_meta.get("request_chars") or _last_turn_chars(task)),
                }
            )
        elif "tool" in task:
            tool_name = str(task["tool"])
            trace_run_id = self.agent.tracer.start(
                f"eval:{task.get('id', 'unnamed')}:{tool_name}",
                meta={"runtime": "eval", "task_id": str(task.get("id", "unnamed")), "tool": tool_name},
            )
            tool_result = self.agent._call_tool(tool_name, dict(task.get("args", {})))
            self.agent.tracer.end(tool_result.output, status="completed" if tool_result.ok else "tool_failed")
            answer = tool_result.output
            tool_logs = [f"TOOL {tool_name} ok={tool_result.ok}\n{tool_result.output}"]
            metrics.update(
                {
                    "tool_call_count": 1,
                    "invoked_tools": [tool_name],
                    "invoked_tools_available": True,
                }
            )
        elif "probe" in task:
            answer, tool_logs, metrics = self._run_probe(task)
            trace_run_id = str(metrics.get("trace_run_id", ""))
        else:
            raw_turns = task.get("turns")
            turns: list[Any] = list(raw_turns) if isinstance(raw_turns, list) else [task["input"]]
            result = None
            all_tool_logs: list[str] = []
            for turn in turns:
                result = self.agent.chat(str(turn))
                all_tool_logs.extend(result.tool_logs)
            assert result is not None
            rows = self.agent.tracer.list_runs(limit=1)
            trace_run_id = str(rows[0]["run_id"]) if rows else ""
            answer = result.answer
            tool_logs = all_tool_logs
            metrics.update(
                {
                    "tool_call_count": len(all_tool_logs),
                    "failed_tool_count": len(result.failed_tools),
                    "stopped_by_limit": result.stopped_by_limit,
                    "invoked_tools": _invoked_from_logs(all_tool_logs),
                    "invoked_tools_available": True,
                    "selected_tools": list(self.agent.last_selected_tools),
                    "selected_tools_available": True,
                }
            )
        duration_ms = int((time.time() - started) * 1000)
        if self.agent is not None:
            usage = dict(self.agent.last_llm_usage)
        estimated_cost = self._estimated_cost(usage)
        score_report = self.score_report(
            task,
            answer,
            tool_logs,
            duration_ms=duration_ms,
            trace_run_id=trace_run_id,
            trace=trace,
            metrics=metrics,
        )
        checks = score_report.booleans()
        applicable = [item for item in score_report.checks if not item.skipped]
        skipped_checks = [item for item in score_report.checks if item.skipped]
        if applicable:
            passed = score_report.passed
            score = score_report.score
            skipped = False
            skip_reason = ""
        elif skipped_checks:
            passed = False
            score = 0.0
            skipped = True
            skip_reason = skipped_checks[0].skip_reason or "no applicable checks"
        else:
            passed = bool(answer.strip())
            score = score_report.score
            skipped = False
            skip_reason = ""
        metrics["task_success"] = passed and not skipped
        metrics["skipped"] = skipped
        if skipped:
            metrics["skip_reason"] = skip_reason
        metrics["first_pass_success"] = passed and not skipped and not metrics.get("failed_tool_count") and not metrics.get("stopped_by_limit")
        eval_result = EvalResult(
            id=str(task.get("id", "unnamed")),
            passed=passed,
            score=score,
            checks=checks,
            answer=answer,
            score_report=score_report.to_dict(),
            tool_logs=tool_logs,
            duration_ms=duration_ms,
            model=model,
            usage=usage,
            estimated_cost_usd=estimated_cost,
            metrics=metrics,
            skipped=skipped,
            skip_reason=skip_reason,
            tags=_task_tags(task),
        )
        self._cleanup_task(task)
        return eval_result

    def _run_target_turns(self, task: dict[str, Any]) -> tuple[list[str], Trajectory | None]:
        raw_turns = task.get("turns")
        turns: list[Any] = list(raw_turns) if isinstance(raw_turns, list) else [task.get("input", "")]
        history: list[dict[str, Any]] = []
        tool_logs: list[str] = []
        attachments = [str(item) for item in task.get("attachments", [])]
        timeout_s = int(task.get("timeout_s", 120))
        last: Trajectory | None = None
        for turn in turns:
            history.append({"role": "user", "content": str(turn)})
            last = self.target.run(
                RunRequest(
                    task_id=str(task.get("id", "unnamed")),
                    messages=list(history),
                    attachments=attachments,
                    timeout_s=timeout_s,
                    metadata={"task": task},
                )
            )
            tool_logs.extend(last.tool_logs)
            history.append({"role": "assistant", "content": last.answer})
        return tool_logs, last

    def skipped_result(self, task: dict[str, Any], reason: str) -> EvalResult:
        """Build a skipped EvalResult for callers enforcing external budgets."""
        return self._skipped_result(task, time.time(), reason)

    def _skipped_result(self, task: dict[str, Any], started: float, reason: str) -> EvalResult:
        return EvalResult(
            id=str(task.get("id", "unnamed")),
            passed=False,
            score=0.0,
            checks={},
            answer="",
            score_report={
                "score": 0.0,
                "passed": False,
                "dimensions": {},
                "checks": [{"name": "task", "passed": False, "skipped": True, "skip_reason": reason}],
            },
            duration_ms=int((time.time() - started) * 1000),
            metrics={"skipped": True, "skip_reason": reason, "task_success": False},
            skipped=True,
            skip_reason=reason,
            tags=_task_tags(task),
        )

    def score(self, task: dict[str, Any], answer: str, tool_logs: list[str], *, duration_ms: int | None = None) -> dict[str, bool]:
        """Return legacy boolean checks for compatibility with existing callers."""
        return self.score_report(task, answer, tool_logs, duration_ms=duration_ms).booleans()

    def score_report(
        self,
        task: dict[str, Any],
        answer: str,
        tool_logs: list[str],
        *,
        duration_ms: int | None = None,
        trace_run_id: str = "",
        trace: dict[str, Any] | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> ScoreReport:
        """Run registered scorers and return a weighted, explainable score report."""
        context = ScorerContext(
            root=self.config.root,
            answer=answer,
            tool_logs=tool_logs,
            duration_ms=duration_ms,
            agent=self.agent,
            target=self.target,
            trace=trace,
            trace_run_id=trace_run_id,
            metrics=metrics or {},
        )
        return self.scorers.run(task, context)

    def _prepare_task(self, task: dict[str, Any]) -> None:
        for row in task.get("setup_files", []):
            if not isinstance(row, dict) or not row.get("path"):
                continue
            path = self._safe_artifact_path(str(row["path"]))
            if path is None:
                raise ValueError(f"eval setup path escapes root: {row['path']}")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(row.get("content", "")), encoding="utf-8")
        for row in task.get("setup_rag", []):
            if not isinstance(row, dict) or not row.get("path"):
                continue
            self.agent.rag_index.ingest(
                str(row["path"]),
                namespace=str(row.get("namespace", self.config.rag_namespace)),
                metadata=dict(row.get("metadata", {})) if isinstance(row.get("metadata"), dict) else {},
                recursive=bool(row.get("recursive", True)),
                prune=bool(row.get("prune", False)),
            )
        for row in task.get("setup_memory", []):
            if isinstance(row, dict):
                self.agent.memory.add(
                    str(row.get("kind", "fact")),
                    str(row.get("content", "")),
                    confidence=float(row.get("confidence", 0.9)),
                    verified=bool(row.get("verified", True)),
                    source="eval_setup",
                )
        for row in task.get("setup_context", []):
            if isinstance(row, dict):
                kind = str(row.get("kind", "note"))
                if kind not in {"message", "note", "artifact", "summary", "decision"}:
                    raise ValueError(f"unsupported eval context kind: {kind}")
                self.agent.context.add(cast(ContextKind, kind), str(row.get("content", "")), role="eval")

    def _cleanup_task(self, task: dict[str, Any]) -> None:
        if task.get("cleanup_setup", True) is False:
            return
        for row in task.get("setup_rag", []):
            if not isinstance(row, dict) or not row.get("path"):
                continue
            source_path = str(row["path"])
            namespace = str(row.get("namespace", self.config.rag_namespace))
            target = (self.config.root / source_path).resolve()
            if target.is_dir():
                prefix = target.relative_to(self.config.root.resolve()).as_posix().rstrip("/")
                for source in self.agent.rag_index.list_sources(namespace=namespace, prefix=prefix):
                    self.agent.rag_index.delete(str(source.get("path", "")), namespace=namespace)
            else:
                self.agent.rag_index.delete(source_path, namespace=namespace)
        root = self.config.root.resolve()
        for row in task.get("setup_files", []):
            if not isinstance(row, dict) or not row.get("path"):
                continue
            path = self._safe_artifact_path(str(row["path"]))
            if path is None or not path.exists() or not path.is_file():
                continue
            path.unlink()
            parent = path.parent
            while parent != root:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent

    def _run_probe(self, task: dict[str, Any]) -> tuple[str, list[str], dict[str, Any]]:
        probe = str(task.get("probe", "")).strip()
        query = str(task.get("input", ""))
        metrics: dict[str, Any] = {
            "selected_tools": [],
            "selected_tools_available": False,
            "invoked_tools": [],
            "invoked_tools_available": False,
            "prompt_chars": 0,
            "tool_call_count": 0,
        }
        if probe == "tool_route":
            selection = self.agent.tool_router.select_report(query)
            metrics.update({"selected_tools": selection.names, "selected_tools_available": True})
            return json.dumps(selection.names, ensure_ascii=False), [f"TOOL_ROUTE {selection.reason}: {', '.join(selection.names)}"], metrics
        if probe == "memory_retrieval":
            return self.agent.memory.context(query), [], metrics
        if probe == "context_retrieval":
            return self.agent.context.prompt_context(query), [], metrics
        if probe == "skill_retrieval":
            return self.agent.skills.context(query), [], metrics
        if probe == "prompt":
            messages = self.agent._messages(query, str(task.get("scratch", "")))
            answer = str(messages[0]["content"])
            metrics.update(
                {
                    "selected_tools": list(self.agent.last_selected_tools),
                    "selected_tools_available": True,
                    "prompt_chars": len(answer),
                }
            )
            return answer, [f"PROMPT chars={len(answer)} tools={len(self.agent.last_selected_tools)}"], metrics
        if probe == "rag_intent":
            intent = self.agent.rag.intent_router.route(query)
            metrics["rag_intent"] = intent.label
            return json.dumps(intent.to_dict(), ensure_ascii=False), [], metrics
        if probe == "rag_retrieval":
            namespace = str(task.get("namespace", self.config.rag_namespace))
            run_id = self.agent.tracer.start(query, meta={"runtime": "eval", "probe": "rag_retrieval"})
            bundle = self.agent._prepare_rag_context(query, namespace=namespace)
            self.agent.tracer.end(bundle.context or "No RAG matches", status="completed")
            metrics.update(
                {
                    "rag_intent": bundle.intent.label,
                    "rag_sources": [hit.chunk.source_path for hit in bundle.hits],
                    "rag_chunks": [hit.chunk.id for hit in bundle.hits],
                    "rag_hit_count": len(bundle.hits),
                    "rag_memory_count": len(bundle.memories),
                    "trace_run_id": run_id,
                }
            )
            return bundle.context or "No RAG matches", [], metrics
        if probe == "rag_grounding":
            namespace = str(task.get("namespace", self.config.rag_namespace))
            run_id = self.agent.tracer.start(query, meta={"runtime": "eval", "probe": "rag_grounding"})
            bundle = self.agent._prepare_rag_context(query, namespace=namespace)
            report = self.agent.rag.evaluate_answer(str(task.get("answer", "")), bundle)
            self.agent.tracer.event("rag_generation_eval", report.to_dict())
            self.agent.tracer.end(str(task.get("answer", "")), status="completed" if report.passed else "ungrounded")
            metrics.update(
                {
                    "rag_intent": bundle.intent.label,
                    "rag_sources": [hit.chunk.source_path for hit in bundle.hits],
                    "rag_chunks": [hit.chunk.id for hit in bundle.hits],
                    "rag_hit_count": len(bundle.hits),
                    "rag_grounded": report.passed,
                    "rag_citation_coverage": report.citation_coverage,
                    "trace_run_id": run_id,
                }
            )
            return json.dumps(report.to_dict(), ensure_ascii=False), [], metrics
        if probe == "task_route":
            task_route = self.agent.coordinator.route_task(query)
            return json.dumps(task_route.to_dict(), ensure_ascii=False), [], metrics
        if probe == "model_route":
            model_route = self.agent.model_router.route(query, recovery_attempts=int(task.get("recovery_attempts", 0)))
            return json.dumps(model_route.to_dict(), ensure_ascii=False), [], metrics
        if probe == "multi_agent_plan":
            roles = [str(role) for role in task.get("roles", [])] or self.agent.coordinator.route_task(query).roles
            plan = self.agent.coordinator._plan_assignments(query, roles)
            return json.dumps(plan, ensure_ascii=False), [], metrics
        if probe == "verification_gate":
            state = {
                "proposed_final": str(task.get("proposed_final", "done")),
                "tool_records": list(task.get("tool_records", [])),
                "recovery_attempts": int(task.get("recovery_attempts", 0)),
            }
            verification_report = self.agent.graph_runtime._verification_report(state)
            return json.dumps(verification_report, ensure_ascii=False), [], metrics
        if probe == "evolution_candidate":
            evolution_report = self.agent.evolution.evolve(
                query,
                trigger=str(task.get("trigger", "tool_failure")),
                category=str(task.get("category", "tool_failure")),
                evidence=[str(item) for item in task.get("evidence", [])],
            )
            promotion = None
            if "promotion_evidence" in task:
                promotion = self.agent.evolution.promote_fingerprint(
                    evolution_report.fingerprint,
                    evidence=[str(item) for item in task.get("promotion_evidence", [])],
                    regression_passed=bool(task.get("regression_passed", False)),
                )
            skill = next((item for item in self.agent.skills.list() if item.name == evolution_report.skill_name), None)
            payload = {
                "report": evolution_report.to_dict(),
                "promotion": promotion,
                "memory_in_context": evolution_report.lesson in self.agent.memory.context(query),
                "skill_status": (skill.metadata or {}).get("status") if skill else "missing",
            }
            return json.dumps(payload, ensure_ascii=False), [], metrics
        if probe == "checkpoint_roundtrip":
            run_id = f"eval_{task.get('id', 'checkpoint')}"
            self.agent.checkpoints.save(run_id, {"run_id": run_id, "user_message": query, "step": 3}, status="interrupted")
            loaded = self.agent.checkpoints.load(run_id)
            return json.dumps(loaded, ensure_ascii=False), [], metrics
        raise ValueError(f"unknown eval probe: {probe}")

    def _safe_artifact_path(self, artifact: str) -> Path | None:
        path = (self.config.root / artifact).resolve()
        try:
            path.relative_to(self.config.root.resolve())
        except ValueError:
            return None
        return path

    def write_report(self, results: list[EvalResult], name: str = "eval") -> Path:
        ts = time.strftime("%Y%m%d_%H%M%S")
        path = self.results_dir / f"{name}_{ts}.json"
        payload = {
            "summary": self.detailed_summary(results),
            "results": [asdict(r) for r in results],
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def report_payload(self, results: list[EvalResult], *, name: str = "eval") -> dict[str, Any]:
        """Return a stable report payload suitable for CI baselines."""
        tasks: dict[str, Any] = {}
        for result in results:
            entry: dict[str, Any] = {
                "passed": result.passed,
                "score": result.score,
                "skipped": result.skipped,
                "skip_reason": result.skip_reason,
                "checks": result.checks,
                "duration_ms": result.duration_ms,
                "score_report": result.score_report,
                "tags": list(result.tags),
                "model": result.model,
                "usage": dict(result.usage),
                "estimated_cost_usd": result.estimated_cost_usd,
                "metrics": dict(result.metrics),
            }
            if result.trials:
                entry.update(
                    {
                        "trials": result.trials,
                        "pass_rate": (result.trial_passed / result.trial_total) if result.trial_total else 0.0,
                        "score_avg": result.score,
                        "score_std": float(result.metrics.get("score_std", 0.0) or 0.0),
                        "flaky": result.flaky,
                    }
                )
            tasks[result.id] = entry
        return {
            "version": 1,
            "name": name,
            "target": {"kind": getattr(self.target, "kind", "unknown"), **self.target.capabilities().to_dict()},
            "summary": self.detailed_summary(results),
            "tasks": tasks,
        }

    def gate(
        self,
        results: list[EvalResult],
        *,
        baseline_path: Path | None = None,
        min_score: float | None = None,
        no_regression: bool = False,
        max_p95_ms: int | None = None,
        max_cost_usd: float | None = None,
        name: str = "eval",
        min_pass_rate: float | None = None,
        strict: bool | None = None,
        tags: list[str] | None = None,
        tag_mode: str = "any",
        risk_veto: bool = True,
    ) -> EvalGateResult:
        """Evaluate results against score thresholds and an optional baseline.

        The gate is intentionally deterministic and local-only so it can run in
        CI without an external service. Baseline files are JSON reports produced
        by :meth:`report_payload` or older reports that contain `summary` and
        `results`.

        ``min_pass_rate`` switches the gate from "any failure fails" to a pass
        rate threshold. ``strict`` forces the legacy behaviour on top of it.
        """
        selected = _filter_results_by_tags(results, tags, tag_mode)
        current = self.report_payload(selected, name=name)
        messages: list[str] = []
        regressions: list[str] = []
        baseline = self.load_baseline(baseline_path) if baseline_path else None
        scored = int(current["summary"].get("scored", 0))
        passed = int(current["summary"].get("passed", 0))
        pass_rate = passed / scored if scored else 0.0
        avg_score = float(current["summary"].get("avg_score", 0.0))
        if tags:
            messages.append(f"tags={','.join(tags)} mode={tag_mode}")
            if not selected:
                regressions.append(f"no tasks matched gate tags: {','.join(tags)}")
        if min_pass_rate is not None:
            if scored == 0:
                regressions.append("no scored tasks; cannot certify pass rate")
            elif pass_rate + 1e-9 < min_pass_rate:
                regressions.append(f"pass_rate {pass_rate:.3f} is below required {min_pass_rate:.3f}")
            messages.append(f"min_pass_rate={min_pass_rate:.3f}")
        effective_strict = (min_pass_rate is None) if strict is None else bool(strict)
        failed = int(current["summary"].get("failed", 0))
        if effective_strict and failed:
            regressions.append(f"{failed} eval task(s) failed")
        if risk_veto and min_pass_rate is not None:
            vetoed = [
                result.id
                for result in selected
                if not result.skipped and any(veto.get("name") for veto in (result.score_report or {}).get("vetoes", []))
            ]
            if vetoed:
                regressions.append(f"risk veto triggered by: {', '.join(vetoed[:5])}")
        if min_score is not None and avg_score < min_score:
            regressions.append(f"avg_score {avg_score:.3f} is below required {min_score:.3f}")
        p95_ms = int(current["summary"].get("p95_duration_ms", 0))
        if max_p95_ms is not None and p95_ms > max_p95_ms:
            regressions.append(f"p95 duration {p95_ms}ms exceeds {max_p95_ms}ms")
        total_cost = float(current["summary"].get("estimated_cost_usd", 0.0))
        if max_cost_usd is not None and total_cost > max_cost_usd:
            regressions.append(f"estimated cost ${total_cost:.6f} exceeds ${max_cost_usd:.6f}")
        if baseline and no_regression:
            regressions.extend(self.compare_reports(current, baseline, only_task_ids=set(current["tasks"])))
        if baseline_path:
            messages.append(f"baseline={baseline_path}")
        if min_score is not None:
            messages.append(f"min_score={min_score:.3f}")
        if strict is True:
            messages.append("strict=true")
        if no_regression:
            messages.append("no_regression=true")
        if max_p95_ms is not None:
            messages.append(f"max_p95_ms={max_p95_ms}")
        if max_cost_usd is not None:
            messages.append(f"max_cost_usd={max_cost_usd:.6f}")
        return EvalGateResult(
            ok=not regressions,
            current=current,
            baseline=baseline,
            messages=messages,
            regressions=regressions,
            pass_rate=pass_rate,
            thresholds={
                "min_pass_rate": min_pass_rate,
                "min_score": min_score,
                "max_p95_ms": max_p95_ms,
                "max_cost_usd": max_cost_usd,
                "strict": effective_strict,
            },
            tags=list(tags or []),
            tag_mode=tag_mode,
            baseline_path=str(baseline_path) if baseline_path else "",
        )

    def load_baseline(self, path: Path | None) -> dict[str, Any] | None:
        if path is None:
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 1, "missing": str(path), "summary": {}, "tasks": {}}
        except Exception:
            return {"version": 1, "invalid": str(path), "summary": {}, "tasks": {}}
        if "tasks" in payload:
            return payload
        tasks = {}
        for item in payload.get("results", []):
            task_id = str(item.get("id", "unnamed"))
            tasks[task_id] = {
                "passed": bool(item.get("passed", False)),
                "score": float(item.get("score", 0.0)),
                "checks": item.get("checks", {}),
                "duration_ms": int(item.get("duration_ms", 0)),
                "score_report": item.get("score_report", {}),
            }
        return {"version": 1, "summary": payload.get("summary", {}), "tasks": tasks}

    def compare_reports(
        self,
        current: dict[str, Any],
        baseline: dict[str, Any],
        *,
        only_task_ids: set[str] | None = None,
    ) -> list[str]:
        """Return human-readable regressions from baseline to current."""
        regressions: list[str] = []
        if baseline.get("missing"):
            regressions.append(f"baseline missing: {baseline['missing']}")
            return regressions
        if baseline.get("invalid"):
            regressions.append(f"baseline invalid: {baseline['invalid']}")
            return regressions
        current_tasks = current.get("tasks", {})
        baseline_tasks = baseline.get("tasks", {})
        for task_id, expected in baseline_tasks.items():
            if only_task_ids is not None and task_id not in only_task_ids:
                continue
            actual = current_tasks.get(task_id)
            if actual is None:
                regressions.append(f"task {task_id} missing from current run")
                continue
            if bool(expected.get("passed", False)) and not bool(actual.get("passed", False)):
                regressions.append(f"task {task_id} regressed from pass to fail")
            expected_score = float(expected.get("min_score", expected.get("score", 0.0)))
            actual_score = float(actual.get("score", 0.0))
            if actual_score + 1e-9 < expected_score:
                regressions.append(f"task {task_id} score {actual_score:.3f} below baseline {expected_score:.3f}")
        base_avg = baseline.get("summary", {}).get("avg_score")
        cur_avg = current.get("summary", {}).get("avg_score")
        if only_task_ids is None and base_avg is not None and cur_avg is not None and float(cur_avg) + 1e-9 < float(base_avg):
            regressions.append(f"avg_score {float(cur_avg):.3f} below baseline {float(base_avg):.3f}")
        return regressions

    def summary(self, results: list[EvalResult]) -> dict[str, Any]:
        """Return the stable, legacy-compatible aggregate result contract."""
        total = len(results)
        passed = sum(1 for r in results if r.passed)
        avg_score = sum(r.score for r in results) / max(1, total)
        return {
            "total": total,
            "passed": passed,
            "failed": total - passed,
            "avg_score": avg_score,
        }

    def detailed_summary(self, results: list[EvalResult]) -> dict[str, Any]:
        """Add operational latency, usage, model, and cost dimensions."""
        summary = self.summary(results)
        scored = [result for result in results if not result.skipped]
        skipped = len(results) - len(scored)
        summary["skipped"] = skipped
        summary["scored"] = len(scored)
        summary["failed"] = max(0, summary["total"] - summary["passed"] - skipped)
        summary["pass_rate"] = summary["passed"] / len(scored) if scored else 0.0
        summary["avg_score"] = (sum(result.score for result in scored) / max(1, len(scored))) if scored else 0.0
        dimension_scores: dict[str, list[float]] = {}
        for result in scored:
            for name, value in (result.score_report.get("dimensions") or {}).items():
                dimension_scores.setdefault(str(name), []).append(float(value))
        summary["dimensions"] = {
            name: sum(values) / len(values) for name, values in sorted(dimension_scores.items()) if values
        }
        summary["risk_vetoes"] = sum(
            1 for result in scored if (result.score_report or {}).get("vetoes")
        )
        durations = sorted(result.duration_ms for result in results)
        p95_index = max(0, min(len(durations) - 1, int(len(durations) * 0.95 + 0.999) - 1)) if durations else 0
        summary.update({
            "p95_duration_ms": durations[p95_index] if durations else 0,
            "estimated_cost_usd": sum(result.estimated_cost_usd for result in results),
            "input_tokens": sum(int(result.usage.get("input_tokens", result.usage.get("prompt_tokens", 0)) or 0) for result in results),
            "output_tokens": sum(int(result.usage.get("output_tokens", result.usage.get("completion_tokens", 0)) or 0) for result in results),
            "models": sorted({result.model for result in results if result.model}),
            "task_success_rate": sum(1 for result in scored if result.metrics.get("task_success")) / max(1, len(scored)),
            "first_pass_success_rate": sum(1 for result in scored if result.metrics.get("first_pass_success")) / max(1, len(scored)),
            "tool_calls": sum(int(result.metrics.get("tool_call_count", 0)) for result in results),
        })
        trial_total = sum(result.trial_total for result in scored)
        if trial_total:
            summary["trial_pass_rate"] = sum(result.trial_passed for result in scored) / trial_total
            summary["flaky_tasks"] = sum(1 for result in scored if result.flaky)
        return summary

    def _estimated_cost(self, usage: dict[str, Any]) -> float:
        input_tokens = float(usage.get("input_tokens", usage.get("prompt_tokens", 0)) or 0)
        output_tokens = float(usage.get("output_tokens", usage.get("completion_tokens", 0)) or 0)
        return (input_tokens * self.config.llm_input_cost_per_million + output_tokens * self.config.llm_output_cost_per_million) / 1_000_000


def render_results(results: list[EvalResult]) -> str:
    total = len(results)
    passed = sum(1 for r in results if r.passed)
    lines = [f"Eval results: {passed}/{total} passed"]
    for result in results:
        mark = "SKIP" if result.skipped else ("PASS" if result.passed else "FAIL")
        lines.append(f"- {mark} {result.id} score={result.score:.2f} duration={result.duration_ms}ms checks={result.checks}")
    return "\n".join(lines)


def render_gate(gate: EvalGateResult) -> str:
    """Render CI gate output in a compact human-readable form."""
    summary = gate.current.get("summary", {})
    lines = [
        "Eval gate: " + ("PASS" if gate.ok else "FAIL"),
        f"- total={summary.get('total', 0)} passed={summary.get('passed', 0)} failed={summary.get('failed', 0)} "
        f"pass_rate={gate.pass_rate:.3f} avg_score={float(summary.get('avg_score', 0.0)):.3f}",
    ]
    for message in gate.messages:
        lines.append(f"- {message}")
    for regression in gate.regressions:
        lines.append(f"- REGRESSION: {regression}")
    return "\n".join(lines)
