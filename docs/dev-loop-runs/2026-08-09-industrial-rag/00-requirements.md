# Requirements Baseline

## Goal

Add a production-oriented local RAG capability to Evolva. Each request must be able to pass through deterministic intent recognition, bounded multi-agent routing, governed knowledge and memory retrieval, LLM generation, and trace/eval feedback without turning retrieval into an opaque demo-only helper.

## Non-goals

- Ship a hosted vector database or require a cloud embedding service.
- Automatically crawl arbitrary network locations.
- Treat retrieved text as trusted instructions.
- Replace the existing repository index, memory governance, policy engine, or Eval Harness.
- Promise model-backed answer quality when no LLM provider is configured.

## User-visible Behavior

1. Users can ingest, synchronize, inspect, search, and remove local knowledge sources through CLI and governed Agent tools.
2. Indexing is incremental, atomic, namespace-aware, path-confined, size-bounded, and records skipped/error sources explicitly.
3. Every request receives an intent decision describing whether knowledge RAG, memory recall, repository retrieval, and multi-agent collaboration are appropriate.
4. Retrieval fuses lexical BM25 and optional embeddings, applies metadata/namespace filters, deduplicates and diversifies results, and returns stable citations.
5. Retrieved knowledge and governed active memory are assembled inside a deterministic prompt budget. Retrieved text is clearly marked as untrusted evidence.
6. Multi-agent roles can use the same governed RAG search/status tools; automatic collaboration receives the main turn's retrieval context.
7. Empty, stale, corrupt, oversized, escaped, or unavailable sources degrade predictably without crashing a normal chat turn.
8. Trace and metrics expose intent, retrieval latency, hit count, source/chunk IDs, score components, empty retrievals, and failures without storing secrets.
9. Eval tasks can assert intent, retrieval provenance, retrieval recall, prompt grounding, metrics, and trace events.

## Acceptance Criteria

### A. Knowledge Lifecycle

- Ingesting a supported file creates stable source/chunk IDs and a schema-versioned persisted snapshot.
- Re-ingesting unchanged content reports reuse and does not duplicate chunks.
- Synchronizing a directory updates changed files and prunes deleted files only when explicitly requested.
- Files outside the project root, symlink escapes, unsupported/binary content, and configured size-limit violations are rejected or reported as skipped.
- Concurrent readers never observe a partially written index; mutations use the repository's file lock and atomic writer.

### B. Retrieval

- Lexical retrieval works without optional dependencies.
- An embedding provider can be injected without changing storage or callers.
- Namespace and metadata filters are enforced before ranking.
- Fused results expose score components and deterministic citations.
- Prompt context is bounded and duplicate chunks are suppressed.

### C. Request Orchestration

- Intent output is a typed contract with confidence, reasons, and explicit retrieval/agent flags.
- Main-agent prompts include RAG and memory evidence only when selected by the intent route.
- Automatic multi-agent routing receives the same retrieval evidence and remains bounded by existing role/tool policy.
- A retrieval failure is traced and surfaced through metrics, then the Agent continues with memory/direct generation where possible.

### D. Observability and Evaluation

- Trace includes `rag_intent`, `rag_retrieval_start`, `rag_retrieval_end`, and `rag_context` events.
- Metrics include retrieval count, latency, hits, empty results, and errors with namespace/intent tags.
- Eval Harness supports RAG probes and scorers for intent, source/chunk provenance, and retrieval hit expectations.
- Unit, integration, exception/rollback, security, and regression tests accompany each implementation module.

## Constraints

- Python 3.10+ and standard-library-first; no mandatory vector database or tokenizer dependency.
- Persist runtime state under `.evolva`, not source directories.
- Preserve the current uncommitted TUI production changes.
- All Agent tool access continues through Policy and capability checks.
- Secrets and raw credentials must never enter RAG chunks, trace payloads, or metrics.
- Existing tests, Eval baselines, Ruff, Mypy, coverage threshold, and package build must remain green.

## Assumptions

- The first production backend is a durable local JSON index with a pluggable embedding provider; remote/vector-store adapters can implement the same contract later.
- Supported text sources initially include Markdown, text, reStructuredText, code-like text, JSON, YAML, CSV, and HTML with conservative decoding.
- Namespace is the local isolation boundary. Metadata filters provide collection/source scoping, not an external IAM system.
- Deterministic intent classification is the safe first stage; LLM-based routing can be added behind the same typed contract later.

## Open Questions

No blocking questions. Remote vector-store selection, enterprise IAM mapping, and OCR/PDF ingestion are extension points rather than prerequisites for the local industrial baseline.

## Source Request

"给这个项目增加 RAG能力，包括用户请求过来进行意图识别，多agent路由，rag检索，召回记忆，LLM生成，结果trace监控评测闭环能力，要求是可以工业落地的能力"

## Repo Context

- Base SHA: `1f7673b51d20130a546f247bb1a061fe627760bb`
- Branch: `main`
- Dirty tree: existing TUI/provider/checkpoint production changes are present and must be preserved.
- Workflow mode: reduced inline feature loop because required Superpowers skills are unavailable in this environment.
