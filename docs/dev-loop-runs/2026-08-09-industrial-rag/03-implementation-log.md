# Implementation Log

## Contracts and Lifecycle

- Added typed intent, chunk, hit, memory evidence, retrieval bundle, ingest/delete report, and grounding report contracts.
- Added schema-versioned atomic persistence, stable IDs, incremental reuse, explicit prune/delete, corruption quarantine, file locking, and hard source/chunk limits.
- Added root confinement, symlink/runtime exclusion, conservative UTF-8 decoding, HTML text extraction, and pre-index redaction.

## Retrieval and Orchestration

- Added BM25 retrieval, optional embedding cosine ranking, reciprocal-rank fusion, metadata filtering, deduplication, source diversification, and stable `[K#]` citations.
- Added deterministic intent routing across knowledge, memory, repository, mixed, and direct requests.
- Added governed memory fusion with `[M#]` citations and bounded untrusted prompt evidence.
- Shared the same retrieval bundle with the main Agent and automatic multi-agent collaboration.
- Added graceful lexical fallback and normal-turn continuation when embedding or retrieval fails.

## Interfaces and Governance

- Added governed `rag_ingest`, `rag_search`, `rag_status`, and `rag_delete` tools.
- Added `evolva rag` CLI operations and `/rag` TUI commands.
- Added namespace allowlists for model-facing tools and explicit operator namespace selection in CLI.
- Added source freshness diagnostics and lifecycle documentation.

## Observability and Eval

- Added RAG intent, retrieval start/end, context, retrieval error, and generation-grounding Trace events.
- Added retrieval count, latency, hit, empty, error, grounding, citation coverage, and ungrounded metrics/alerts.
- Added RAG Eval probes/scorers, four deterministic tasks, a baseline, and a CI quality gate.
- Forwarded exact probe run IDs to scorers to avoid latest-trace races.

## Production Hardening Review

- Excluded missing and modified sources from retrieval until an explicit re-ingest refreshes the snapshot.
- Preserved legacy Memory context when RAG is disabled or an intent route produces no retrieval context.
- Made failed embedding snapshots retryable, validated vector dimensions/values, and added bounded provider batches.
- Added an absolute semantic threshold so the relative fusion score cannot promote every weak semantic candidate.
- Limited grounding checks to citations actually rendered into the prompt and added conservative claim/evidence lexical support.
- Prevented namespace status calls from revealing other namespace names.
- Cached parsed snapshots in-process and added source read-stability checks.
