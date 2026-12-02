# EASE · Evaluation-driven Agent Self-Evolution

> Run one deterministic evaluation against a local agent and get explainable evidence plus verifiable improvement suggestions — **read-only by default; verified candidates can be written back explicitly, with snapshots for rollback**.

EASE is an evaluation and self-evolution advisory system for local agent projects. Its agent-engine kernel is ported from [Evolva](https://github.com/koppx/Evolva) (Apache-2.0); on top of that kernel, the target-connection layer, white-box scanning layer, and web product layer are built from scratch:

- Connect to any local agent: **a running service**, or **a process started and managed by EASE**
- Run deterministic evaluations against a unified task set, with explainable scores and evidence
- Mine improvement candidates (prompt / skill docs / config) from failed trajectories
- Validate candidates with **shadow reruns** to prove they actually help
- Produce unified diffs and advisory notes; **nothing is written back by default** — only shadow-verified candidates can be applied after explicit confirmation, and every write keeps an EASE snapshot for rollback (no commits, no PRs)

---

## Why "EASE"

| Stage | What the system does |
|---|---|
| Connect | Attach to a target: external / managed access |
| Evaluate | Deterministic assertions + trajectory assertions + LLM judge |
| Evidence | Failure clustering, root-cause attribution, citable evidence chains |
| Advise | Structured increments + diffs, with impact scope and risk |
| Verify | Shadow reruns against the same task set to measure actual gains |
| Retain | Experience library with RAG; later suggestions retrieve past lessons |

---

## Core Loop

```
connect target → scan project → prepare task set → evaluate → score / gate
      → mine evidence → generate candidates → shadow-rerun verify → export diff
```

## Two Access Modes

| | Running service (external) | Managed process (managed) |
|---|---|---|
| Prerequisite | The agent is already running and exposes an OpenAI-compatible endpoint | You provide a start command; EASE spawns the process |
| Lifecycle | Owned by the user | Port polling until ready → evaluate → process-group teardown |
| To the upper layers | Identical (same `TargetAdapter`) | Identical |

Target protocols go beyond OpenAI-compatible APIs: `http_json` lets a manifest declare request templates and response extraction paths, supporting plain JSON and SSE streaming — custom routes such as `POST /api/v1/agent/chat` work without code changes. The `mcp` connector evaluates a stdio MCP server directly: the evaluation prompt is passed as the first string argument of the target tool, the answer is the tool's text output, and one process is reused across tasks.

## Tech Stack

- **Engine**: Python 3.12 · FastAPI · Pydantic v2 · SQLite
- **Model access**: OpenAI SDK / LiteLLM
- **RAG**: sentence-transformers (bge-small-zh) · sqlite-vec
- **Protocols**: HTTP / OpenAI-compatible · custom JSON / SSE (`http_json`) · MCP (stdio / streamable HTTP)
- **Frontend**: Vue 3 · Vite · Vuestic UI · Pinia
- **Sample targets**: LangGraph.js · NestJS · Prisma/MySQL

## Layout

```
evolva/                 # agent kernel (ported from Evolva) + self-built connectors/project/web layers
  connectors/           # target connections: native / http_openai / http_json / process_http / mcp
  project/              # white-box layer: discover / manifest / scanner / diff / safety
  web/                  # web service: store / worker / FastAPI / SSE
frontend/               # Vue3 frontend (projects / task sets / runs / suggestions)
docs/                   # product, development, and API docs
```

## Quick Start

> Commands use `evolva`; the legacy `agentclinic` console script remains as a compatibility alias with identical behavior.

```bash
# 0. Install (Python side)
python -m pip install -e ".[dev,web]"

# One-click start
#   Windows cmd / double-click: start.bat
#   WSL / Git Bash: ./start.sh
# Optional: SKIP_FRONTEND=1 ./start.sh starts backend only; API_PORT=8790 changes the port

# Manual start:
# 1. Start the EASE API
evolva serve --host 127.0.0.1 --port 8787

# 2. Start the frontend (another terminal)
cd frontend && npm install && npm run dev
# Open http://127.0.0.1:5173

# 3. Point EASE at a project root; it auto-detects the runtime and writes a manifest
#    (stored under ~/.ease; project sources are never touched)
evolva init --project ./my-agent
# Skip this step if a project.yaml already exists

# 4. No task set yet? Let EASE generate one (offline rule-based by default)
evolva taskset generate --project ./my-agent --mode rules
# Output: ~/.ease/projects/my-agent/tasksets/generated.jsonl
# --dry-run previews content; --mode auto appends LLM-generated tasks when OPENAI_API_KEY is set

# Or run an evaluation purely from the CLI (reports and suggestions go under ~/.ease/)
evolva run --project ~/.ease/projects/my-agent/project.yaml \
           --taskset ~/.ease/projects/my-agent/tasksets/generated.jsonl \
           --target managed

# Reports and suggestions land in ~/.ease/projects/<id>/reports/
#   <run>.json             evaluation report
#   <run>.suggestions.json suggestion candidates (with unified diffs; nothing written back)

# Optional: slice declared surfaces into deterministic section anchors (file:line ranges;
# suggestions can link straight to a section)
# evolva project scan --project ~/.ease/projects/my-agent/project.yaml --max-anchors 100 --json

# 5. Mount EASE as an MCP stdio server in any MCP client
evolva mcp-server
```

> On first start, if `~/.ease` does not exist but `~/.agentclinic` does, EASE **copies** the old directory and generates an `ease.db` snapshot; the old directory is kept read-only and never deleted. `EASE_HOME` picks a different location (the legacy `AGENTCLINIC_HOME` variable is still recognized).

The web UI's "connect project" flow also accepts a project root directly (Windows paths such as `D:\frontend\my-agent` are converted to WSL paths automatically): click **Detect** to preview the generated manifest with notes and warnings, then **Confirm** to register it.

Web pages: project list → connection config (target / surfaces) → task-set management → evaluation runs (live SSE events) → suggestion center → change records → experience library. Task sets are archived per project under `<ease_home>/projects/<project_id>/tasksets/`; the task-set page supports per-project selection, preview, rename, delete, and same-name overwrite. "Generate task set" supports rule-based generation (offline) and optional LLM augmentation; generated tasks are previewed/edited before saving. The project page remembers the last task set per target and can start a run directly. The suggestion center supports accept/dismiss, shadow verification, outbox export, controlled write-back, and RAG ablation with/without the experience library; only `verified` candidates show "write back to source", with file- and line-level diffs shown before applying, and affected tasks are re-evaluated automatically after write-back.

Candidate lifecycle: `proposed → accepted/dismissed`, shadow reruns move candidates to `verified/rejected`, write-back enters `applying → applied`, and export marks them `exported`. Shadow verification and export only write to `<ease_home>/projects/<id>/outbox/` and SQLite. Write-back is restricted to files declared in manifest `surfaces` **and** Markdown / plain text (`.md/.markdown/.mdx/.txt/.prompt`): an EASE snapshot is stored first (`<ease_home>/projects/<id>/changes/<change_id>/`), then the file is replaced atomically; the "change records" page can roll back to any snapshot precisely. Code files (`.ts/.py` etc.) declared in `surfaces` are scanned only — they never receive write-backs.

Post-write evaluation: managed targets (`process_http`) re-run affected tasks automatically; external targets (`http_openai/http_json`) are not restarted automatically — the evaluation is flagged "pending reload" until you rebuild/restart and click "re-evaluate" on the change page. If an old task set uses scenario names the target no longer knows, map them via `scenario_aliases` in the manifest.

The MCP server exposes seven tools — `list_projects / list_tasksets / generate_taskset / run_eval / get_report / propose_candidate / verify_candidate` — and deliberately provides no write-back tool.

## Docs

| Doc | Content |
|---|---|
| [docs/PRODUCT.md](docs/PRODUCT.md) | Product positioning, users, loop, pages, metrics, demo script |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | Architecture, core abstractions, patch list, milestones, test strategy |
| [docs/API.md](docs/API.md) | HTTP API, SSE, report and candidate contracts, task-set format, data tables |
| [docs/UPSTREAM_README.md](docs/UPSTREAM_README.md) | Original readme of Evolva, the kernel source project (archived) |

## Relationship with Evolva

- The agent kernel (execution engine, memory, skills, RAG, loops, workflow, tool layer) is ported verbatim from [Evolva](https://github.com/koppx/Evolva) (Apache-2.0); its copyright notice is retained in LICENSE as the license requires.
- The evaluation layer adapts the kernel in exactly two ways: the eval entry point takes an injected `TargetAdapter` (Evolva's native agent becomes `EvolvaTargetAdapter`, used for regression self-tests), and checks whose capabilities the target lacks are marked `skipped` and excluded from the score denominator (upstream counted them as failures).
- The target-connection layer (connectors), the white-box layer (project), and the web product layer (web + frontend) are all built from scratch.
- EASE is an independent project and does not track Evolva upstream. The internal Python package stays named `evolva` only because the ported kernel files import it; the product name is **EASE** and the CLI entry point is `evolva`.

## License

Apache-2.0. The kernel source project Evolva is also Apache-2.0; its copyright and license notices are retained as the license requires.
