# Implementation Plan

## Architecture

Keep `EvolvaTUI` as the runtime/controller and make the Textual app a stateful view. Add small contracts for permission modes, provider protocols, typed failures, editor state, queued prompts, and file checkpoints. Runtime events remain the shared transport between the agent worker and both terminal frontends.

## Delivery Order

1. Add failing tests for approval routing, endpoint resolution, error classification, compact layout, editor behavior, queueing, cancellation, rewind, and status fields.
2. Implement permission modes and the non-blocking Textual approval surface; remove implicit bypass from the local launch script and restrict its permissions.
3. Add provider protocol auto-detection, Responses API normalization, structured `LLMError`, and `/doctor` preflight diagnostics.
4. Replace the append-only editor with cursor/history/completion/multiline behavior and a dynamic slash menu generated from one command catalog.
5. Compress the header, collapse trace at narrow widths, and add responsive status rendering.
6. Queue prompts submitted while busy, implement retry state, and align Ctrl+C/Ctrl+D/exit semantics.
7. Emit tool-start and response-delta events, consume them incrementally, and preserve partial output on failure.
8. Persist governed file preimages, expose `/rewind` preview/apply/force, and test conflict handling.
9. Run targeted probes at 80x24 and 120x35, full tests, Ruff, Mypy, eval smoke checks, and package build.

## Validation Gates

- Each module lands with its tests in the same change.
- Targeted tests run after each module; full verification runs only after all targeted gates pass.
- Interactive acceptance records exact widget dimensions and approval/queue states.
- Provider tests use deterministic mocked transports; the local AK/SK script is used only for an explicit opt-in smoke test and its secret is never logged.

## Rollback Boundaries

- Permission, provider, editor, queue, and rewind are separate modules with additive public contracts.
- Provider `auto` mode preserves existing Chat Completions behavior for ordinary `/v1` base URLs.
- The legacy inline TUI remains available if Textual startup fails.
- File rewind refuses divergent files by default and never touches paths outside the configured project root.

## Observability

- Trace events: `approval_decision`, `provider_request`, `provider_error`, `tool_call_start`, `llm_delta`, `prompt_queued`, `prompt_retried`, `file_checkpoint`, `file_rewind`.
- Metrics: provider errors/retries, approval wait duration, queue depth, cancellation count, rewind conflicts/restores.
- UI: permission mode and queue depth are persistent; transient failures retain request id and recovery actions.
