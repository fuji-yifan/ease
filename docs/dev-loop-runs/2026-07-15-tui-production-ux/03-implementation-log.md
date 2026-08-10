# Implementation Log

Implementation started from clean `main` at `1f7673b`.

## Batch 1: Permission Runtime and Approval Closure

- Added explicit `ask`, `accept-edits`, `plan`, and `bypass` permission modes.
- Routed Textual `y`, `a`, and `n` input back to the blocking policy confirmation.
- Made the active permission mode visible and cycleable with `Shift+Tab`.
- Removed the local launcher's implicit `--yes` bypass and changed its mode to owner-only.
- Verified by the permission decision table, real Textual approval worker test, and status rendering test.

## Batch 2: Provider Protocol and Failure Contracts

- Added Chat Completions and Responses API endpoint normalization, request conversion, response parsing, tool calls, and SSE streaming.
- Added typed provider failures for configuration, authentication, request, rate limit, timeout, network, and provider faults.
- Added bounded retries, request IDs, redacted provider bodies, and `/retry` prompt retention.
- Added asynchronous `/doctor` preflight that exercises the configured endpoint without freezing or finishing an Agent run.
- Verified by payload, parser, SSE, native tool, redaction, retry, probe, and TUI error tests.

## Batch 3: Compact Layout and Editor

- Reduced the brand area to one content line and made the tool panel collapse below `100x28`.
- Added cursor movement, word navigation, Home/End, deletion, undo, history draft restoration, multiline entry, and Slash completion.
- Added a dynamic Slash Command palette and scrollable conversation/tool surfaces.
- Verified with Textual at `80x24` and `120x35`, including exact widget dimensions and command completion.

## Batch 4: Streaming, Queueing, and Run Control

- Added incremental answer deltas while hiding internal JSON action streams.
- Added tool-start, plan, model-route, verification, recovery, and resume progress events.
- Preserved busy-time input in a FIFO queue and automatically started the next prompt after success or failure.
- Changed terminal semantics so `Ctrl+C` cancels an active run or clears a draft, while `Ctrl+D` performs guarded exit.
- Verified by graph streaming, partial-response, queue transition, busy submission, cancellation, and exit-state tests.

## Batch 5: File Rewind and Engineering Status

- Captured governed write preimages and postimages in owner-only atomic checkpoint files.
- Added conflict-checked `/rewind show` and `/rewind apply`, with explicit approval and optional force restore.
- Added branch/dirty state, session, permission mode, context usage, elapsed time, queue depth, token usage, tools, and optional cost to the status line.
- Verified by existing-file restore, created-file removal, conflict, force, path escape, size, permissions, Agent integration, and TUI command tests.

## Batch 6: Documentation and Release Gates

- Synchronized README commands and keyboard behavior with the implemented TUI.
- Added 40 focused production-UX tests alongside the implementation.
- Final evidence: focused regression suite `47 passed`; full suite `233 passed, 1 skipped`; coverage `77%`; Ruff and Mypy passed; all six Eval gates passed at `1.0`; isolated sdist and wheel build succeeded.
