# Plan Review Rounds

## Round 1: Architecture

Decision: approved with changes.

- Keep RAG separate from Repo Index and Memory governance.
- Use a local atomic index as the first backend and make embeddings injectable.
- Retrieve once per turn, then share bounded evidence with the main Agent and automatic multi-agent route.
- Preserve Policy and capability checks for every model-facing lifecycle operation.

## Round 2: Security and Operations

Decision: approved after namespace hardening.

- Confine sources to the project root and reject symlink escapes, runtime state, binary files, and oversized files.
- Redact secrets before persistence and mark retrieved text as untrusted evidence.
- Restrict model-facing tools with `EVOLVA_RAG_ALLOWED_NAMESPACES`; namespace selection is not delegated to prompt text.
- Report fresh, stale, and missing sources through `rag status`.

## Round 3: Verification

Decision: approved.

- Added unit, integration, failure-degradation, concurrency, security, CLI/TUI, Trace, metric, and Eval coverage.
- Removed mutable namespace switching from Eval probes so concurrent probes cannot alter shared retrieval state.
- Kept citation evaluation scoped to citation validity and coverage; it is not presented as semantic entailment verification.

## Residual Scope

- The local JSON backend is bounded to 50,000 chunks by default and is not a distributed vector database.
- Enterprise identity and tenant mapping remain the responsibility of the calling service or deployment policy.
- OCR/PDF ingestion, remote stores, and semantic faithfulness judges remain adapter-level follow-up work.
