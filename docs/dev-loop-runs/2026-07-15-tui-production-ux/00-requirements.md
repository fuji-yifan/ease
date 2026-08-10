# Requirements Baseline

## Goal

Make Evolva's Textual TUI usable for long-running repository work: permissions must be explicit and non-blocking, input must not be lost, provider failures must be actionable, progress must be visible, and file-changing turns must be recoverable.

## Delivery Modules

| Module | Goal | Input | Output | Dependencies |
| --- | --- | --- | --- | --- |
| Permission runtime | Route every approval response back to the waiting agent and expose the active mode | policy approval request, keyboard or submitted response | once/session/deny decision and visible mode | PolicyEngine, TUIConfirmation |
| Provider adapter | Send requests to the configured API protocol and classify failures | runtime provider config and LLM messages | normalized LLMResponse or typed LLMError | AgentConfig, OpenAICompatibleLLM |
| Responsive shell | Keep conversation usable at 80x24 and below | terminal resize, panel preference | compact one-column layout with optional trace panel | Textual widgets |
| Command editor | Provide cursor editing, history, completion, multiline input, and slash discovery | key, paste, command catalog | edited draft or submitted message | Textual message loop |
| Run control | Preserve input while busy and make cancellation follow terminal conventions | submitted prompt, Ctrl+C, active run | queued prompt, cancellation, or confirmed exit | CancellationToken, worker queue |
| Live feedback | Expose model, tool, verification, and response progress while work is active | trace and token events | incremental conversation/tool output | TraceRecorder, graph runtime |
| Failure recovery | Convert exceptions into actionable UI state and retain failed prompts | provider/tool/runtime exception | classified error, retry/resume actions | LLMError, checkpoints |
| File rewind | Restore files changed by a recorded turn without rewriting conversation history | run id and file checkpoint | conflict-checked restore report | governed mutating tools, checkpoint store |
| Engineering status | Show permission, Git, session, context, elapsed time, queue and model | runtime and repository state | width-aware status line | git, AgentSession, usage |

## Acceptance Criteria

1. A Textual approval prompt accepts `y`, `a`, and `n` without deadlocking; bypass mode is visibly labeled and is not the local launch-script default.
2. `/responses`, `/chat/completions`, and version-root base URLs resolve to the correct endpoint. Responses API content and function calls normalize to `LLMResponse`.
3. Authentication, network, rate-limit, timeout, cancellation, and provider errors expose a stable kind, status, request id, retryability, and suggested action.
4. At 80x24 the conversation body has at least eight rows, the trace panel is collapsed, and the brand occupies no more than three rows.
5. The editor supports cursor movement, Home/End, word deletion, draft-preserving history, slash completion/menu, multiline insertion, and Unicode paste.
6. Input submitted during a run is queued instead of discarded. The next prompt starts after the active run, and `/queue` can inspect or clear pending prompts.
7. Ctrl+C cancels an active run, clears a non-empty idle draft, and only requests exit when idle with no draft. Ctrl+D and `/exit` use confirmed exit semantics.
8. Model/tool/verification events appear before the final answer. Compatible chat providers can emit response text incrementally.
9. A failed prompt remains retryable with `/retry`; structured UI errors include the category, retry count/request id when available, and a concrete next action.
10. Preimages for governed file writes are persisted per run. `/rewind` previews checkpoints and restores only files that have not diverged unless forced.
11. The status line includes permission mode, Git branch/dirty state, session, model, context estimate, elapsed time, queue depth, and token usage within available width.
12. Existing CLI/TUI commands remain compatible, and unit, integration, type, lint, and targeted interactive tests pass.

## Test Matrix

| Requirement | Unit | Integration | Failure / rollback |
| --- | --- | --- | --- |
| Approval | mode decision table | Textual key to waiting worker | deny, timeout, cancellation |
| Provider | endpoint/payload/parser | mocked HTTP responses | 401/403/429/timeout/malformed body |
| Layout | compact-state calculation | Textual 80x24 pilot | tiny viewport remains navigable |
| Editor | editing state transitions | Textual key and paste events | empty history, long and multiline drafts |
| Queue/cancel | queue state | active worker then queued launch | cancelled/error run still advances queue |
| Live feedback | event formatting/SSE parser | trace callback to widgets | partial stream and disconnect |
| Errors | exception classifier | error to retry flow | non-retryable auth and retryable network |
| Rewind | preimage serialization/conflicts | governed write then restore | changed-after-run conflict and force restore |
| Status | width-aware fields | Git/session/runtime refresh | non-Git directory and slow Git fallback |

## Non-goals

- Run multiple parent conversations concurrently in one TUI.
- Emulate every readline/emacs key binding.
- Snapshot arbitrary filesystem mutations outside governed roots.
- Make a network request automatically on every startup.

## Constraints

- Python 3.10 and Textual 0.89 compatibility.
- No mandatory third-party line editor, database, or hosted service.
- Policy and sandbox remain the only tool-execution path.
- Secrets must not be printed, traced, committed, or stored in world-readable files.

## Repo Context

- Base branch: `main`
- Base SHA: `1f7673b51d20130a546f247bb1a061fe627760bb`
- Initial worktree: clean
- Source: production TUI review supplied by the user on 2026-07-15.
