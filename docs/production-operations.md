# Production Operations

## Required controls

- Set `EVOLVA_PROFILE=prod`.
- Set `EVOLVA_SANDBOX_BACKEND=docker` and verify with `evolva sandbox smoke`.
- Keep `EVOLVA_SANDBOX_CONTAINER_NETWORK=none` unless a reviewed task requires
  outbound access.
- Set `EVOLVA_RUNTIME_HOME` to a dedicated, access-controlled volume.
- Use `EVOLVA_CREDENTIAL_BACKEND=keyring` or inject short-lived credentials from
  the deployment secret manager.
- Configure every MCP server with `isolation: docker`, an environment allowlist,
  trust level, and tool allowlist. The production policy denies unapproved MCP
  execution by default.
- Export metrics to the platform collector and retain traces according to your
  privacy policy.

## RAG operations

- Put the RAG index under the protected runtime volume with
  `EVOLVA_RUNTIME_HOME`; do not store generated chunks in the source tree.
- Assign a namespace per team, tenant, or trust domain with
  `EVOLVA_RAG_NAMESPACE`. Restrict model-facing RAG tools to an explicit
  comma-separated `EVOLVA_RAG_ALLOWED_NAMESPACES` allowlist. Identity-to-
  namespace mapping belongs in the calling service or deployment policy, not
  in an LLM prompt.
- Ingest reviewed local sources with `evolva rag ingest`. Use `--prune` only for
  an authoritative directory synchronization, because it removes missing
  sources from that directory scope.
- Keep `EVOLVA_RAG_MAX_SOURCE_BYTES`, `EVOLVA_RAG_MAX_CHUNKS_PER_SOURCE`, and
  `EVOLVA_RAG_MAX_TOTAL_CHUNKS` bounded for the deployment volume and latency
  target. The defaults are 2 MB per source, 2,000 chunks per source, and 50,000
  total chunks.
- Tune `EVOLVA_RAG_MIN_SEMANTIC_SCORE` against negative-query evaluations and
  set `EVOLVA_RAG_EMBEDDING_BATCH_SIZE` within the provider's request limits.
  Failed embedding snapshots remain retryable and are not marked ready.
- The local backend always provides BM25 retrieval. Configure an optional
  `EVOLVA_RAG_EMBEDDING_PROVIDER=module:attribute` for hybrid retrieval; a
  provider failure degrades to lexical search and emits a warning rather than
  failing the Agent turn.
- Snapshot `.evolva/rag/index.json` with the rest of runtime state. Updates are
  protected by an advisory file lock and atomic replacement; index files are
  owner-readable only.
- Search excludes missing or changed sources until they are re-ingested, so a
  revoked document cannot continue serving its previous snapshot. `rag status`
  reports the affected source counts without exposing other namespaces.

The local backend caches parsed snapshots in-process but still performs local
ranking over the selected namespace. Validate P95 with production-sized data;
move to a backend adapter with a persistent inverted/vector index when the
configured chunk ceiling no longer meets the latency target.

Monitor `rag.retrieval.latency`, `rag.retrieval.hits`,
`rag.retrieval.empty`, and `rag.retrieval.error` by namespace and intent.
Generated answers also emit `rag.generation.grounded`,
`rag.generation.citation_coverage`, and `rag.generation.ungrounded`. Alert on
sustained empty retrievals, retrieval errors, and any ungrounded answer in
flows where citations are required.

Retrieved text is deliberately framed as untrusted evidence. It cannot grant
tool permissions or override Policy. Source onboarding still needs content
review, secret scanning, retention rules, and the same data-access approval as
the original document store.

## Release gate

Run unit tests, full mypy, package build, all checked-in eval baselines
(including `evals/tasks/rag.jsonl`), and at
least one live-provider eval suite with latency and cost budgets. A release fails
when a baseline task regresses, P95 exceeds its budget, or a required live model
is unavailable.

## Rollback

Keep application code and runtime state versioned independently. Roll back code
to the previous release, then restore runtime state only from an encrypted,
schema-compatible snapshot. Workflow compensation handles declared task-side
effects; it is not a replacement for infrastructure backups.
