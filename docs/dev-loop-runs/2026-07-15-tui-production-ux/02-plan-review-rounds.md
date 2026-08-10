# Plan Review Rounds

## Round 1: Runtime Integrity

- Approval must be resolved by the Textual event loop while the agent worker waits; no UI-thread blocking calls.
- Permission mode decisions remain downstream of PolicyEngine denies. A UI mode can grant only requests the policy already allowed.
- Busy input is copied to a queue before the editor clears it.

Result: approved with explicit worker/UI ownership and queue ordering tests.

## Round 2: Provider Compatibility

- Endpoint behavior is explicit and testable; `/responses` is never suffixed with `/chat/completions`.
- Responses API tools and output are normalized at the client boundary so the graph remains protocol-neutral.
- Typed errors redact response bodies before display and preserve request metadata.

Result: approved with auto-detection compatibility tests and redaction checks.

## Round 3: Recovery Safety

- Rewind stores file preimages before the first governed mutation in a run.
- Restore compares current content with the recorded postimage, refuses conflicts by default, and supports explicit force only.
- Shell/Python mutations that cannot be attributed to a path are reported as unsupported rather than implied to be recoverable.

Result: approved with conflict and out-of-root tests.

## Round 4: UX Acceptance

- Compact layout is state-driven from terminal dimensions and does not mutate the user's trace-panel preference.
- The command list, help text, completion, and slash menu use one source of truth.
- Ctrl+C behavior is covered for active, drafted, and idle states.

Result: approved. Implementation may proceed.
