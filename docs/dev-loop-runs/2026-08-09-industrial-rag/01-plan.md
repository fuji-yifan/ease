# Industrial RAG Implementation Plan

## Architecture Summary

The implementation adds a bounded RAG domain layer between request routing and prompt assembly:

`request -> RAGIntentRouter -> RAGPipeline -> RAGIndex + MemoryStore -> bounded evidence -> multi-agent/main LLM -> Trace + metrics -> Eval`

`RAGIndex` owns source lifecycle, chunking, persistence, filtering and ranking. `RAGPipeline` owns request-level fusion of knowledge and governed memory. `EvolvaAgent` owns orchestration, trace/metric emission and graceful degradation. CLI/TUI and Agent tools expose governed lifecycle operations.

## Delivery Tasks

### 1. Contracts and configuration

- Add typed intent, source, chunk, hit, ingest report and retrieval bundle contracts.
- Add RAG state path, enable flag, namespace, source/chunk limits, top-k, score threshold and prompt budget configuration.
- Verification: configuration relocation, validation and serialization unit tests.

### 2. Knowledge indexing and lifecycle

- Implement confined path discovery, conservative text decoding, deterministic overlapping chunking, stable IDs, content hashes, incremental reuse, explicit prune, namespace deletion and atomic locked persistence.
- Verification: unit tests for unchanged reuse, changed update, prune, path escape, symlink escape, oversized/binary skip, corruption recovery and concurrent-safe writes.

### 3. Hybrid retrieval and prompt evidence

- Implement BM25 lexical ranking, optional embedding cosine score, reciprocal-rank fusion, thresholding, source-aware diversification, metadata filters and stable citations.
- Sanitize and bound retrieved evidence as untrusted data.
- Verification: lexical recall, embedding injection, namespace/filter isolation, dedupe/diversification and context budget tests.

### 4. Intent, memory and Agent orchestration

- Add deterministic request intent routing for direct/knowledge/memory/repository/mixed intents.
- Fuse active governed memories with knowledge hits.
- Prepare retrieval once per turn, pass it to automatic multi-agent collaboration and main LLM prompt, and clear turn state afterward.
- Verification: intent matrix unit tests; integration tests for prompt assembly, shared multi-agent context, memory filtering and retrieval-failure degradation.

### 5. Governed interfaces and observability

- Add `rag_ingest`, `rag_search`, `rag_status`, and `rag_delete` tools and capabilities.
- Add `evolva rag ingest/search/status/delete` CLI and matching `/rag` command handling.
- Emit trace events and metrics for intent, lifecycle, latency, hits, empty results and errors.
- Verification: tool-policy integration, CLI tests, trace schema/provenance assertions, metric assertions and failure-path tests.

### 6. Eval loop and documentation

- Add Eval Harness `rag_retrieval` and `rag_intent` probes plus RAG-specific scorers.
- Add deterministic RAG eval tasks and baseline.
- Document operations, configuration, citations, trust model and runbook.
- Verification: RAG Eval gate at 1.0; all existing Eval gates and full test suite remain green; Ruff, Mypy, coverage and build pass.

## Expected Files

- New: `evolva/agent/rag.py`, `tests/test_rag.py`, `evals/tasks/rag.jsonl`, `evals/baselines/rag.json`
- Updated: `evolva/config.py`, `evolva/agent/core.py`, `evolva/agent/capabilities.py`, `evolva/agent/multi_agent.py`, `evolva/tools/builtin.py`, `evolva/eval/harness.py`, `evolva/eval/scorers.py`, `evolva/cli.py`, `evolva/tui.py`, README files

## Test Strategy

- Unit: contracts, path confinement, chunking, persistence, ranking, filters, intent and prompt rendering.
- Integration: request route -> retrieval -> memory -> multi-agent/main prompt -> trace/metrics.
- Exception/rollback: corrupt index, failed embedding provider, failed retrieval, skipped source, explicit prune and no partial snapshot.
- Security: symlink/path escape, namespace isolation, secret redaction and untrusted-context framing.
- Regression: full Pytest, all Eval baselines, Ruff, Mypy, coverage and package build.

## Review Notes

- Architecture: approved inline; RAG lifecycle is isolated from `core.py` and embedding/storage remain pluggable.
- Test strategy: approved with required failure-degradation, filter isolation and trace provenance cases.
- Product/spec: approved; commands cover both direct operators and autonomous Agent use.
- Risk/complexity: approved with explicit local-backend scope and no claim of enterprise IAM or hosted-vector-store support.

## Main Risks

- Prompt injection from indexed documents: mitigate with untrusted evidence framing and no tool execution from retrieved text.
- Stale index: expose source hashes/status and explicit synchronization behavior.
- Retrieval latency/size: cap source bytes, chunk count, top-k and prompt characters; emit latency metrics.
- Memory contamination: include only active, confidence-qualified, non-expired namespace memory via existing governance.
- Existing dirty tree: edit shared files narrowly and never revert unrelated TUI work.
