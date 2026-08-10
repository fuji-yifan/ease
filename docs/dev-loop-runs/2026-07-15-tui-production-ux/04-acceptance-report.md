# Acceptance Report

Status: implementation passed; local Provider endpoint requires configuration correction.

| # | Requirement | Implementation | Verification evidence |
| --- | --- | --- | --- |
| 1 | Approval cannot deadlock | Textual approval routing and four permission modes | worker receives `once`; mode decision table passes |
| 2 | Permission posture is visible | status line and `Shift+Tab` / `/permissions` | `perm:ask` and `perm:bypass` rendering tests |
| 3 | Provider protocol is resolved correctly | Chat Completions and Responses adapters | endpoint/payload/response/tool-call unit tests |
| 4 | Provider failures are actionable | typed `LLMError`, `TUIFailure`, `/retry`, active `/doctor` | auth/redaction/retry/probe and non-blocking error tests |
| 5 | Standard terminal remains usable | compact responsive Textual layout | `80x24`: brand `74x1`, chat `74x12`, tools `0x0` |
| 6 | Input behaves like a terminal editor | cursor, word, history, multiline, undo, completion | editor state and Slash palette tests |
| 7 | Busy input is not lost | FIFO pending input queue | success/error transition and Textual submission tests |
| 8 | Cancellation follows terminal conventions | `Ctrl+C` interrupt/clear and guarded `Ctrl+D` exit | cancellation token and draft retention tests |
| 9 | Answers and tools expose progress | Responses/Chat SSE plus graph deltas and tool-start events | streaming parser and runtime event integration tests |
| 10 | Failed changes can be undone | governed file checkpoints and `/rewind` | restore/conflict/force/security/integration tests |
| 11 | Status supports repository work | Git, session, permission, context, elapsed, queue, token, tools, cost | wide and compact status tests |
| 12 | Existing Agent behavior does not regress | full test, Eval, type, lint, coverage, and build gates | all gates below passed |

## Gate Results

- Focused TUI/provider/checkpoint tests: `47 passed`.
- Full Pytest suite: `233 passed, 1 skipped`.
- Coverage: `77%`, above the configured `75%` threshold.
- Ruff: passed.
- Mypy: passed on 53 source files.
- Eval: smoke `2/2`, repo index `2/2`, security `8/8`, scorers `2/2`, trace artifacts `1/1`, agent quality `43/43`; every gate scored `1.0` with no regression.
- Textual probes: `80x24` and `120x35` passed; the wide viewport restored the `37x24` tool panel.
- Package build: `evolva-0.1.0.tar.gz` and `evolva-0.1.0-py3-none-any.whl` built successfully.
- `git diff --check`: passed.

## Real Provider Probe

The ignored local launcher resolves to Responses mode and the exact configured endpoint, so the former `/responses/chat/completions` concatenation bug is fixed. The configured endpoint `https://ai-coder.bytedance.net/responses` currently returns HTTP 404; `/v1/responses` and `/api/v3/responses` also returned 404 during diagnosis. Evolva now surfaces this as `REQUEST ERROR / HTTP 404` with `/doctor` and `/config wizard` actions. The endpoint must be corrected from authoritative Provider configuration before model-backed acceptance can pass.

The local launcher remains ignored, contains no tracked credential changes, no longer bypasses approvals by default, and has mode `0700`.
