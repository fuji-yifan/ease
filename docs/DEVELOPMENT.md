# EASE — 项目开发文档

> 版本：v1.0
> 内核来源：koppx/Evolva（Apache-2.0，agent 内核原样移植）
> 定位：独立项目。agent 引擎内核移植自 Evolva，在其上自研目标连接、白盒扫描与 Web 产品层：通过 Web 界面连接本地 agent 项目，自动评测并输出**可执行的改进建议 + diff**。
>
> 命名约定：对外产品名 **EASE（评测驱动的智能体自进化）**，CLI 主入口为 `evolva`（旧名 `agentclinic` 保留为兼容别名），内部 Python 包保持 `evolva`（内核文件的 import 路径依赖它）。

---

## 1. 项目概述

### 1.1 目标

给定一个本地 agent 项目（例如 LangGraph.js + NestJS 的 agent），EASE 能够：

1. 通过两种方式连接目标：**已在运行的服务**或**由 EASE 托管启动的本地进程**；
2. 用统一的评测任务集跑一轮确定性评测；
3. 对结果打分、做回归门检查；
4. 从失败证据中挖掘改进候选（prompt / 技能文档 / 配置）；
5. 通过**影子重跑**验证候选是否真的有效；
6. 输出建议与 unified diff；默认不写回，验证通过的候选可在人工确认后受控写回并保留快照回退。

### 1.2 非目标

- 不做自动写回、自动提交、自动开 PR（写回必须显式确认）。
- 不评测只有浏览器 UI、没有可编程入口的 agent。
- 不重写 Scorer 算法；对移植内核评测语义的适配仅限两处——注入 `TargetAdapter`、能力缺失按 `skipped` 计（不计入分母）。
- 不引入 Docker（受开发环境约束）。

### 1.3 关键约束

| 约束 | 说明 |
|---|---|
| 内核保持 | 移植的内核文件保持原样，只做注入点改造，native 路径行为与改造前一致 |
| 默认只读 | 评测、验证与导出对被检项目只读；只有 verified 候选显式确认后才写回 surfaces |
| 能力感知 | 目标不具备的能力（trace / memory / setup）对应检查项标记 `skipped`，不是 `failed` |
| 安全 | 禁止 `shell=True`、SSRF 防护、路径越界防护、密钥脱敏 |

---

## 2. 总体架构

```
┌─────────────────────────────────────────────────────────┐
│  Web 前端 (Vue3 + Element Plus)                          │
│  项目列表 / 连接配置 / 任务集 / 评测运行 / 建议中心          │
└───────────────────────┬─────────────────────────────────┘
                        │ HTTP + SSE
┌───────────────────────▼─────────────────────────────────┐
│  Web 层 (FastAPI)  evolva/web                            │
│  routers / store(SQLite) / worker / sse / mcp_server     │
└───────────────────────┬─────────────────────────────────┘
                        │
┌───────────────────────▼─────────────────────────────────┐
│  引擎层（Evolva 内核）                                    │
│  EvalHarness → ScorerRegistry → Gate                     │
│  DreamEngine / EvolutionAnalyzer / RAG / Loop            │
└───────────────────────┬─────────────────────────────────┘
                        │ TargetAdapter
┌───────────────────────▼─────────────────────────────────┐
│  目标连接层  evolva/connectors                            │
│  evolva_native │ http_openai │ http_json │ process_http │ mcp_stdio │
└───────────────────────┬─────────────────────────────────┘
                        │
┌───────────────────────▼─────────────────────────────────┐
│  被检本地 agent 项目（只读）  evolva/project               │
│  manifest / scanner / diff / safety                      │
└─────────────────────────────────────────────────────────┘
```

### 2.1 分层职责

- **连接层**：把「不同形态的目标」统一成 `TargetAdapter`。
- **白盒层**：读取本地项目文件，产出 diff 的锚点。
- **引擎层**：评测、评分、门禁、证据挖掘、候选生成与验证。
- **Web 层**：编排任务、持久化、实时事件、对外 API。
- **前端**：只消费 API，不承载业务逻辑。

---

## 3. 核心抽象

### 3.1 能力模型

```python
class Capability(StrEnum):
    RUN = "run"                  # 必选：能执行一轮对话
    STREAM = "stream"            # 支持流式
    TRACE = "trace"              # 能输出结构化轨迹
    SESSION = "session"          # 支持多轮 / sessionId
    READ_CONFIG = "read_config"  # 可读取 prompt / skill
    WRITE_CONFIG = "write_config"# 可写回（默认关闭）
    SETUP = "setup"              # 支持注入文件 / 记忆 / 上下文


@dataclass
class Capabilities:
    caps: set[Capability]
    lifecycle: Literal["external", "managed"]
    protocol: str          # "openai_chat" | "evolva_native" | "mcp"
    version: str = ""
```

### 3.2 运行契约

```python
@dataclass
class RunRequest:
    task_id: str
    messages: list[dict]        # OpenAI 消息数组
    attachments: list[str]      # 本地绝对路径
    timeout_s: int = 120


@dataclass
class Trajectory:
    answer: str
    tool_calls: list[dict] = field(default_factory=list)
    failed_tools: list[dict] = field(default_factory=list)
    trace: dict | None = None   # None 时 trace 类 scorer 自动 skipped
    usage: dict = field(default_factory=dict)
    latency_ms: int = 0
    raw: dict = field(default_factory=dict)


class TargetAdapter(ABC):
    def capabilities(self) -> Capabilities: ...
    def run(self, req: RunRequest) -> Trajectory: ...
    def start(self) -> None: ...   # managed 才实现
    def stop(self) -> None: ...
    def health(self) -> bool: ...
```

### 3.3 证据包

`EvidenceBundle` 是 Dream 与 Analyzer 的唯一输入，解耦内核对 `agent.tracer` 的强依赖。

```python
@dataclass
class EvidenceBundle:
    traces: list[dict] = field(default_factory=list)
    eval_reports: list[dict] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    project_files: list[dict] = field(default_factory=list)
    experiences: list[dict] = field(default_factory=list)  # RAG 经验
```

### 3.4 改进候选

```json
{
  "id": "cand_xxx",
  "fingerprint": "sha256[:16]",
  "title": "表单设计任务未校验字段类型",
  "category": "prompt|skill|config",
  "affected_surfaces": ["skills/form-designer.skill.md"],
  "evidence_ids": ["trace_1", "task_T7"],
  "proposed_change": {
    "kind": "add_rule|add_example|tighten_section",
    "anchor": {"file": "...", "line_start": 12, "line_end": 20},
    "text": "..."
  },
  "verifier": {"type": "shadow_rerun", "tasks": ["T7"], "expect": {"score_delta": ">=0"}},
  "risk": "low|medium|high",
  "confidence": 0.0,
  "status": "proposed|verifying|verified|rejected|exported"
}
```

---

## 4. 目录结构

```
evolva/
  connectors/
    __init__.py
    base.py                 # Capability / Capabilities / RunRequest / Trajectory / TargetAdapter
    evolva_native.py        # EvolvaTargetAdapter
    http_openai.py          # 已运行服务
    process_http.py         # 托管本地进程
    mcp_client.py           # SUT 为 MCP Server
    registry.py             # 工厂 + 参数校验
  project/
    __init__.py
    manifest.py             # project.yaml
    scanner.py              # 只读扫描 + anchor
    diff.py                 # unified diff 渲染
    safety.py               # 路径 / 命令 / 符号链接防护
  agent/
    evidence.py             # 新增 EvidenceBundle
  web/
    app.py
    deps.py
    store.py
    worker.py
    sse.py
    mcp_server.py
    routers/
      __init__.py
      projects.py
      targets.py
      runs.py
      candidates.py
      artifacts.py
      events.py
  loops/templates/health_check.json
  tasksets/
    smoke.jsonl
    langgraph_agent.jsonl

web/                        # Vue3 + Vite + Element Plus + Pinia
  src/
    api/
    stores/
    views/{Projects,Targets,Taskset,RunDetail,Candidates}.vue
    components/
```

---

## 5. 精确 patch 清单

> 行号为编写文档时的参考位置；实施时以 `grep` 定位为准。

| # | 文件 | 位置 | 改动 | 兼容策略 |
|---|---|---|---|---|
| P1 | `evolva/eval/harness.py` | :54 `self.agent = EvolvaAgent(...)` | `self.target = target or EvolvaTargetAdapter(config)`；`self.agent` 仅在 native 时返回底层实例 | 移植的原测试走 native |
| P1 | 同上 | :99 `self.agent.chat(...)` | `traj = self.target.run(RunRequest(...))` | — |
| P1 | 同上 | :102 / :114 | tracer / usage 改读 `traj.trace` / `traj.usage` | native 内部仍用原 tracer |
| P1 | 同上 | :159 `ScorerContext(agent=self.agent)` | 增加 `target`、`trace` 字段 | 旧字段保留 |
| P1 | 同上 | `report_payload()` | 追加 `target: {kind, protocol, lifecycle, version, caps}` | 契约只增不改 |
| P1 | 同上 | `_prepare_task` | target 无 `SETUP` → 任务 `skipped` | — |
| P2 | `evolva/eval/scorers.py` | `ScoreCheck` | 新增 `skipped: bool`、`skip_reason: str`；分母排除 skipped | 旧报告可解析 |
| P2 | 同上 | :412 `memory_contains_scorer` | 无 memory 能力 → skipped | 核心修复 |
| P2 | 同上 | :425 `context_contains_scorer` | 无 context 能力 → skipped | 核心修复 |
| P2 | 同上 | :469 `trace_event_scorer` | `ctx.trace is None` → skipped | 核心修复 |
| P2 | 同上 | :499 `trace_schema_scorer` | 同上 | 核心修复 |
| P2 | 同上 | :520 `trace_not_contains_scorer` | 同上 | 核心修复 |
| P3 | `evolva/agent/dream.py` | :242 `__init__(agent, dreams_dir)` | 新增 `evidence: EvidenceBundle`；agent 与 evidence 二选一 | 传 agent 走原逻辑 |
| P3 | 同上 | :265-267 | 改读 `self.evidence.load_*()` | — |
| P3 | 同上 | :772 `_promote_candidate` | 外部目标改为 `export_change()` 落 `outbox/`；仅 `WRITE_CONFIG` 允许直写 | 核心改动 |
| P4 | `evolva/agent/evolution_analyzer.py` | `TraceEvolutionAnalyzer.analyze` | 输入 `NormalizedTrace`；无 trace 降级为答案质量 + 失败工具分析 | — |
| P4 | 同上 | `apply_proposals()` | 拆为 `render_proposals()` / `export_proposals()` | 不写回 |
| P5 | `evolva/eval/harness.py` | 构造函数 | 新增 `target` 关键字参数 | 默认 None |
| P6 | `evolva/cli.py` | 新命令 | `serve` / `project add|scan` / `target up|down|status` / `run` | 不影响旧命令 |
| P7 | `evolva/loops/templates/health_check.json` | 新增 | 评测流水线，全部 `promotion=false` | 复用 LoopSpec |
| P8 | `evolva/eval/__init__.py` | 导出 | `TargetAdapter` / `Capabilities` / `Trajectory` | — |

---

## 6. 模块设计

### 6.1 `connectors/http_openai.py`

- 请求：`POST {base_url}/chat/completions`，`{model, messages, temperature, stream:false}`。
- 工具轮次：响应含 `tool_calls` 时回填工具结果，直到 `finish_reason != "tool_calls"`，上限 `max_tool_rounds`（默认 5）。
- 重试：仅 429 / 5xx / 超时，指数退避，总预算受 `execution_limits` 约束。
- 超时：连接 5s、读取 120s，可按项目覆盖。
- `capabilities()`：`RUN` 必有；`SESSION` 视是否暴露会话参数；**不声明 TRACE**。

### 6.2 `connectors/process_http.py`

- 命令来自 manifest 的 `commands.start`，**数组形式**、`shell=False`、启动前过白名单。
- 生命周期：
  1. `spawn(command, cwd=project_root, env=allowlisted_env)`
  2. 端口轮询：`health_path` HTTP 200 或 TCP connect，最长 60s
  3. 代理到 `http_openai`
  4. 退出：进程组 `SIGTERM` → 5s → `SIGKILL`
- 日志：`.evolva/runs/{run_id}/target.log`（stdout + stderr 合并），前端可读尾部 200 行。
- 端口冲突：从 manifest 起始值自动 +1，并在报告中注明实际端口。
- 环境变量：只透传 `env_allowlist` 声明项，绝不透传 `os.environ`。

### 6.2b `connectors/http_json.py`（自定义 HTTP 路由）

不是所有 agent 都是 OpenAI 兼容接口。`http_json` 用声明式配置把任意 chat 路由映射到统一的 `Trajectory`：

- 请求：`path`/`method`/`headers`，`request` 模板递归渲染 `${prompt}`、`${task_id}`、`${messages}`（整表）、`${session_id}`、`${model}`；header 里的 `${ENV}` 从环境变量展开，token 不必写进 manifest。
- 响应：`response.answer/session_id/tool_calls/usage` 用 `$.a.b[0].c` 或 JSON Pointer 取值；不配时自动尝试 `answer/content/message/reply/data.*/choices[0].message.content`。
- 流式：`stream: {format: sse|ndjson}`，默认事件名 `session/delta/tool_start/tool_result/message/error/done`，字段与事件名均可覆盖。答案优先取 `message` 事件，缺失时拼接 `delta`；工具调用按 `callId` 合并 start/result；`done.usage` 归一成 `prompt_tokens/completion_tokens`。
- 会话：`session: none | reuse`；`reuse` 会把从响应/`session` 事件捕获的 id 注入下一次请求。
- 托管：`process_http` 加 `protocol: http_json` + `base_path`，端口被自动改写后客户端 base_url 同步更新。
- `capabilities().protocol == "http_json"`；SSE 模式额外声明 `STREAM`，其余能力不虚报。

### 6.2c `connectors/mcp_stdio.py`（MCP server 即评测对象）

`mcp` 连接器把被评测实体定为 **stdio MCP server 上的工具**：评测提示词作为该工具的首个 string 参数，答案取工具返回内容里所有 text 的拼接。

- 传输：stdin/stdout 逐行 newline-delimited JSON-RPC 2.0，**没有 Content-Length 帧**（MCP stdio 不加 HTTP 帧）；协议版本固定 `2025-03-26`，规避 2025-06-18 起要求 `contextId` 的握手。
- 生命周期：`run()` 惰性 `start()`（spawn → `initialize` → `notifications/initialized` → `tools/list` → 首次 `tools/call`），**跨任务复用同一进程**；`close()` 发 `shutdown` 后按进程组 SIGTERM → 5s → SIGKILL 回收。`lifecycle_for("mcp") == "managed"`（免 HTTP 健康探测）。
- 工具名 `tool`（默认 `chat`）；`arg_name` 为空时从 `tools/list` 的 `inputSchema.properties` 取第一个 string 参数名，兜底 `prompt`。
- 错误语义：叫不到目标工具 `MCP_TOOL_NOT_FOUND`（附可用列表）；JSON-RPC error 帧 `MCP_ERROR`；等响应时子进程退出 `MCP_PROCESS_DIED`；超时 `MCP_TIMEOUT`；`isError:true` 结果保留答案但记入 `tool_logs`。
- 命令同样过 `_validate_command` 白名单；环境变量只透传声明的 `env_allowlist`，绝不透传整个 `os.environ`。
- **读线程陷阱**：子进程 stdout 是管道，`BufferedReader.read(65536)` 会阻塞到凑满 65536 字节或 EOF——存活的 server 逐行应答会让读线程饿死，所有请求都超时。必须用 `read1(65536)`（只读当前可用字节）。
- `capabilities()`：仅 `RUN`；`protocol == "mcp"`，其余能力不虚报。

### 6.3 `connectors/evolva_native.py`

包装 `EvolvaAgent`，把 `chat()` 的结果映射为 `Trajectory`，`trace` 从 tracer 取。用于保证移植过来的内核原测试不变、也作为自测用例。

### 6.4 `project/manifest.py`

```yaml
id: lowcode-agent
name: 低代码平台 Agent
root: /mnt/d/frontend/低代码平台/apps/agent
targets:
  local_http:
    type: http_openai
    base_url: http://127.0.0.1:3000/v1
    model: deepseek-chat
  managed:
    type: process_http
    command: ["pnpm", "run", "start:dev"]
    cwd: .
    health_path: /health
    port: 3000
    startup_timeout_s: 60
    env_allowlist: ["NODE_ENV", "DEEPSEEK_API_KEY"]
# 旧任务集用子 agent 名当页面场景时，映射到目标真正认识的场景名。
scenario_aliases:
  submission: data-analysis
  template: template-creator
  workflow: workflow-node
surfaces:
  skills: ["skills/*.skill.md"]
  prompts: ["src/**/*.prompt.ts"]
  config: ["agent.config.json"]
safety:
  deny_paths: [".git", ".env", "node_modules"]
```

`scenario_aliases` 在 `${task.scenario}` 渲染前生效，未命中的场景原样透传（`http_json` 与 `process_http` 均支持）。

带会话的目标可声明 `session: task`，并在 `request` 里放 `sessionId: ${session_id}`：同一任务的多轮 `turns` 复用 SSE `session` 事件捕获的会话 id，任务一换就清空重开，避免不同任务串会话（`session: reuse` 仍是整个连接复用）。

### 6.5 `project/scanner.py`（已实现）

- 只读遍历 `surfaces` 中的 glob，产出 `SurfaceFile {key, rel_path, path, text, sha256, newline, bom, writable}`。
- 跳过越界路径、`safety.deny_paths`（默认加 `.git`）、非 UTF-8 与超过 256KB 的文件。
- `writable` 为真表示该文件可以接收 guidance 块；只有 Markdown / 纯文本后缀（`.md/.markdown/.mdx/.txt/.prompt`）可写回。
- 扫描结果供建议引擎定位提示词/技能文件；后续 M4 再升级为行级 `Anchor {line_start, line_end, content_hash}`。
- 对应 API：`GET /api/projects/{id}/surfaces[/content]`。

### 6.6 `project/diff.py` + `safety.py` + `advisor.py`（已实现，diff 不落盘）

- `PathGuard` 拒绝绝对路径、`..` 越界与 deny 段。
- 建议引擎基于报告证据（失败断言、skipped 原因、效率指标）生成候选：`prompt / safety / tool_use / efficiency / observability / capability`。
- 只在声明了 surface 时把约束写入带 `ease:begin/end` 标记的 guidance 块，并生成 `unified diff`；新建议按 guidance 哈希写入独立的 `ease:begin:<hash> kind=<category>` 块，不同类别的建议可在同一文件共存，同类别的旧块会被新建议自动替换（无 kind 的历史块在行级内容相近时自动迁移），文件不会堆积过时块；无 key 的旧块与 `evolva:begin/end` legacy 标记仍被原地识别与更新。
- 候选缓存到 `<report>.suggestions.json`，每个候选带 `writes_back: false`（表示「当前未写回」）。M4 起候选同步写入 SQLite 并支持生命周期、影子验证与 outbox 导出。写回是独立状态机：仅 `verified` 候选可经 `/api/candidates/{id}/apply` 进入 `applying → applied`，写回前创建快照，仅写入 manifest `surfaces` 声明的文件。写回时基于文件**最新内容**重算 after：文件在候选生成后被其他写回修改时自动 rebase（块 upsert 只增删 EASE 自己的块，不覆盖其余内容）；文件已含该建议则跳过，全部文件已含时返回 `NO_CHANGES`；`before_sha256` 仅用于识别候选是否仍基于当前版本，匹配时才校验 `after_sha256`。
- 生成期只对可写文本 surface（`.md/.markdown/.mdx/.txt/.prompt`）产出 `files[].diff`；`.ts/.py` 等代码文件即使声明在 `surfaces` 里也只参与扫描，不会得到 diff，`apply_supported=false`。写回器同样以 `UNSUPPORTED_SURFACE_KIND` 拒绝代码文件，避免把 Markdown 追加进源码。

### 6.7 `web/worker.py`（已实现）

- 每个 run 一个后台 daemon 线程；托管目标由 `ProcessHttpTarget` 拉起子进程并在 `finally` 中回收进程组。
- 事件写入 `event` 表并通过 SSE 推送：`run_started / task_started / task_done / suggestions_ready / run_finished / run_cancelled / error`。
- 取消：HTTP `DELETE /api/runs/{id}` → 置 cancel 标志 → 当前任务结束后标记 `cancelled`；托管进程随 worker 退出回收。

### 6.8 `project/evidence.py` + `project/verifier.py` + `web/service.py`（已实现，M4）

- `EvidenceBundle` 是 DreamEngine 解耦接缝：把报告归一为 `EvidenceItem`，并通过 `dream_evidence()` 输出 DreamEngine 兼容字典；advisor 与后续 LLM 假设生成共用。
- 影子重跑：`PromptOverlayTarget` 在请求首部临时插入 system overlay，`verify_candidate()` 对受影响任务重跑并比较前后分数；`extra_overlay` 参数用于挂接经验库（RAG 消融）。项目文件永不修改。
  - 支持 `http_openai`、`process_http` 与 `http_json`。`http_json` 没有自由的 system 槽位，因此 overlay 同时放进 `RunRequest.metadata["ease_overlay"]`：请求模板引用 `${messages}` 时随 system 消息下发，引用 `${overlay}` 时显式嵌入；否则要求模板使用 `${prompt}`（overlay 前置到 prompt）。三者都没有时影子验证返回 `unsupported` 并提示改模板。
- `web/service.py` 集中候选生命周期（验证/导出/历史合并）与消融逻辑，Web API 与 MCP Server 共用。
- 消融：`POST /api/runs/{id}/ablation` 对每个候选做两次影子重跑（无经验 / 有经验），输出 `verified_rate_delta`，不持久化验证状态。

### 6.9 `web/mcp_server.py`（已实现，M4）

stdio + JSON-RPC 2.0，逐行收发；启动命令 `evolva mcp-server`。工具：

| 工具 | 作用 |
|---|---|
| `list_projects` | 列出已注册项目 |
| `list_tasksets` | 列出该项目用过的任务集路径 |
| `run_eval` | 启动一轮评测，可等待完成并返回 run |
| `get_report` | 取报告 |
| `propose_candidate` | 生成候选（不写回） |
| `verify_candidate` | 影子重跑验证 |

### 6.10 `project/discover.py`（已实现，免手写 manifest）

给定项目根目录，只读扫描并生成 manifest，避免用户手写 `project.yaml`：

- **Node**：读 `package.json`，按 `start:dev → dev → start → serve` 选脚本；按 lockfile 选 `pnpm/yarn/npm`；端口优先取 `PORT=`/`--port`，否则按框架默认（Next/Nuxt/Nest/Express/Fastify/Koa=3000）；健康路径取 `/health|healthz|ready|live`，默认 `/health`。
- **Python**：`pyproject/requirements` 含 fastapi/uvicorn/flask/starlette 时生成 `uvicorn <module>:<app>`（`_detect_python_app` 正则找 `X = FastAPI(`），默认端口 8000。
- 密钥/模型：从文本中识别 `OPENAI_API_KEY` 等环境变量名与 `*_MODEL`，写入 `api_key_env`/`model` 和 `env_allowlist`（只放行必要变量）。
- 路径：`resolve_input_path()` 接受 Linux/WSL 路径与 Windows 盘符路径（`D:\foo` → `/mnt/d/foo`，优先走 `wslpath`），Web 与 CLI 共用。
- 健康路径：优先取同运行时源码里的绝对路由（Node 看 `.ts/.js`，Python 看 `.py`），再识别 NestJS 的 `@Controller` + `@Get` + `setGlobalPrefix` 组合（如 `/api/v1/agent/healthz`），最后才回退到文档里的绝对路径与 `/health`。
- 中文/非 ASCII 目录名不会都退化成 `project`：slug 为空时用 `project-<sha1 前 8 位>`。
- surfaces：按文件名/路径识别 `prompt` / `skills` / `config`；未发现时只给 guidance、不生成 diff。
- 未发现 OpenAI 兼容路由（`/v1/chat/completions`、`openai`）时给出 warning，提示改 `type: http_openai` 或自定义 `base_url`。
- `write_manifest()` 拒绝写入被检项目内部；默认落到 `<ease_home>/projects/<id>/project.yaml`。CLI 对应 `evolva init --project DIR [--out FILE] [--dry-run] [--force]`，Web 对应 `POST /api/projects/detect` 与 `POST /api/projects`（传目录）。

---

## 7. API 契约

```
# 已实现
GET    /api/health
POST   /api/projects/detect              {path: "/abs/project-dir-or-manifest"}
POST   /api/projects                     {path: "/abs/project-dir-or-manifest"}
GET    /api/projects
GET    /api/projects/{id}
GET    /api/projects/{id}/surfaces
GET    /api/projects/{id}/surfaces/content?path=
GET    /api/tasksets/preview?path=
POST   /api/projects/{id}/tasksets/generate    生成草稿（不落盘）
GET    /api/projects/{id}/tasksets             列出项目任务集
POST   /api/projects/{id}/tasksets/save        保存草稿（overwrite 才覆盖同名）
PATCH  /api/projects/{id}/tasksets/{name}      重命名
DELETE /api/projects/{id}/tasksets/{name}      删除（历史 run 保留原路径）
POST   /api/runs                         {project_id, target, taskset}
GET    /api/runs/{id}
DELETE /api/runs/{id}
GET    /api/runs/{id}/events?after=
GET    /api/runs/{id}/events/stream      SSE
GET    /api/runs/{id}/report
GET    /api/runs/{id}/suggestions?refresh=
POST   /api/runs/{id}/ablation           RAG 有/无经验库消融
GET    /api/projects/{id}/experience?q=&limit=
GET    /api/candidates/{id}
PATCH  /api/candidates/{id}              {status}
POST   /api/candidates/{id}/verify       影子重跑（不写项目）
POST   /api/candidates/{id}/export       仅落 outbox，不写回
POST   /api/candidates/{id}/apply        受控写回（仅 verified，需 confirm）
POST   /api/changes/{id}/rollback        按快照回退（默认拒绝覆盖漂移，可 force）
GET    /api/projects/{id}/changes        变更记录列表
GET    /api/changes/{id}                 变更详情（含 diff）

# P1
POST   /api/projects/{id}/scan           行级 anchors
POST   /api/projects/{id}/targets        在线创建 target
POST   /api/targets/{id}/up / down
GET    /api/targets/{id}/health
```

### 7.1 任务集 JSONL

```json
{"id":"T1","turns":["帮我设计一张员工信息表"],"scorers":["contains","latency"],
 "expected_contains":["表单"],"max_duration_ms":15000,"requires":["run"]}
```

`requires` 声明所需能力；target 不满足时该任务 `skipped`。

**工具断言（P0-A1）**：任务可用 `expected_tools`（必须调用）、`forbidden_tools`（禁止调用）与 `expected_tool_sequence`（按顺序出现）配合 `tools_used` / `tool_sequence` 评分器。工具名必须来自能力目录或项目上下文。目标未暴露工具调用信号（`invoked_tools_available=false`）时检查记为 `skipped`；声明可用但列表为空则失败。`split:holdout` / `split:dev` 标签决定三集验证的留出集（无显式标签且任务 ≥8 时按 `sha256(task_id) % 5 == 0` 确定性抽取）。

LLM 任务集生成会先解析技能 frontmatter，构建能力目录（Agent/scenarios/tools + 会话能力），再按覆盖契约生成：每个 Agent 场景至少一条、横切轴（routing/boundary/guardrail/tool-use/confirmation/multi-turn/efficiency）各至少一条，`tags` 带 `cap:<axis>`。草稿响应附 `coverage` 与未覆盖告警；单条 `turns` 会被规范成 `input`。任务不再只见 surfaces 文本，避免只生成聊天问答类用例。

### 7.2 报告契约（在内核报告契约基础上只增不改）

```json
{
  "version": "1",
  "name": "...",
  "target": {"kind": "http_openai", "protocol": "openai_chat",
             "lifecycle": "external", "caps": ["run"], "version": "1"},
  "summary": {"total": 10, "passed": 7, "failed": 1, "skipped": 2, "score": 0.875},
  "tasks": [
    {"id": "T1", "status": "passed",
     "metrics": {"invoked_tools": ["search"], "invoked_tools_available": true,
                 "selected_tools_available": false, "prompt_chars": 84},
     "checks": [{"name": "contains", "passed": true, "skipped": false,
                 "dimension": "quality", "weight": 1.0,
                 "evidence": "...", "expected": "...", "actual": "..."}]}
  ]
}
```

`metrics` 由 harness 统一填充：原生 chat 目标从运行日志解析工具调用，外部目标读取 connector `Trajectory.raw["_ease"]` 的 `tool_calls_available` / `request_chars`；不可用时工具断言 `skipped` 而非失败。

### 7.3 影子验证与抽象 guidance（P0-B1/B2 设计摘要）

- **候选 guidance**：默认按维度输出抽象规则（correctness/safety/tool_use/confirmation/efficiency 模板），任务字面量只保留在 `evidence`；`literal_leak()` 对归一化逐字 ≥8 字符或最长公共子串 ≥12 的命中判高危，高危时下调置信度。`project.yaml` 的 `advisor.guidance_style` / `advisor.allow_literal_guidance` 可切换旧字面量模式。候选的 evidence 不含留出集任务。
- **三集影子验证**：`affected`（evidence 命中的开发集失败任务）/ `regression`（报告已通过的开发集任务，优先同 `cap:` 标签）/ `holdout`（留出集）。verdict 口径：`verified` 需 affected Δ ≥ `min_delta` 且留出集未回退；`weak` 为提升不足或缺留出集；`rejected` 为分数下降或有回归。配置来自 `project.yaml` 的 `verification` 段（`min_delta/max_affected/max_regression/max_holdout/regression_epsilon/holdout_epsilon`）。
- **写回后复评**：`evaluate_after_apply` 复用同一套三集逻辑，返回 `verdict`/`degraded`；`degraded=true` 表示写回后未达 verified 门槛，前端提示并保留回滚。
- **经验库**：仅 `verdict=verified` 的候选自动沉淀经验；`weak/unsupported/error` 保持候选原状态、禁止写回。

### 7.4 任务质量守卫、经验回路与回评明细（P1-A3/B3/B4 设计摘要）

- **任务质量守卫（A3）**：`taskset_gen.validate_tasks()` 在生成截断后运行，输出 `{score, errors, warnings, dropped}`。规则：`unknown_scenario`（scenario 不在能力目录且无别名映射）、`ungrounded_literal`（`expected_contains` 中 ≥4 字且非内置行为词、在 surfaces/README/能力目录/别名中找不到）、`no_behavior_assertion`、`efficiency_only`、`duplicate_task`（同 scenario 字符 3-gram Jaccard ≥0.8，保留首个、其余计入 `dropped`）、`confirmation_weak`、`multi_turn_no_dependency`、`boundary_weak`。规则生成同样附带 quality，前端生成弹窗按 code 聚合展示，`errors` 非空不建议保存。
- **经验进入候选回路（B3）**：`advisor.retrieve_lessons()` 用失败 check 名 + 失败任务 `tags` 构造查询，检索 `active` 经验（limit 5），丢弃 literal_leak 高危与空 lesson，同类别最多 2 条；`_inject_lessons()` 按候选 category 追加 `- [经验] …` 行，含 surfaces 的候选重新生成 diff 与 block_key，`used_experience` 参与 fingerprint（经验变化会形成新候选）。`service`/`worker` 生成建议前检索，影子验证后按 verdict 回写 `usage_count/success_count`（同 verdict 重复验证不重复记账）；`store.add_experience` 把 literal 或空 guidance 替换为抽象模板，证据追加 `{verification, holdout_delta}`；写回复评 `verdict=rejected` 时来源经验置 `stale`。
- **变更复评明细（B4）**：`ChangeEval` 携带 `groups`（affected/regression/holdout 三组 delta 与回归任务），变更详情 degraded 横幅按三集展开；列表摘要保留 `degraded` 供「未达门槛」徽标。e2e 用例 `test_degraded_after_apply_eval_and_rollback` 用 fake target 模拟「受影响提升但留出集回归」→ `verdict=rejected`/`degraded=true` → 回滚恢复精确字节。

### 7.5 项目侧 scorer 插件与能力目录兜底（P2-A2/A4a 设计摘要）

- **scorer 插件（A2）**：`evolva/eval/scorer_plugins.py::load_scorer_plugins(spec)` 先 `build_default_registry()`，再按 manifest `scorer_plugins` 逐个加载。路径必须相对 `spec.root`、`.py` 后缀、`resolve()` 后仍在 root 内（拒绝绝对路径、`..`、符号链接逃逸）；模块以 `ease_scorer_plugin_<uuid>` 名字 `importlib` 加载，避免命名冲突。插件导出 `SCORERS` 字典或 `register(registry)` 两种形态，注册经过 `_GuardedRegistry`/`_register_scorer` 统一校验：名字非空、函数可调用、**不得覆盖内置或其他插件已注册的名字**，整包未注册任何 scorer 也报错。**fail-closed**：任何路径/导入/注册错误抛 `ScorerPluginError`（带 hint），worker 把整个 run 置 error，verifier 回 `status=error`，CLI `evolva run` 打印后返回 2；未配置时与默认注册表完全一致。接线点：`worker._execute`、`verifier._run_evaluation`（影子验证同样生效）、`cli.run_cmd`。插件进程内执行，信任级别等同 `process_http` 托管命令，文档标注只加载可信代码。
- **能力目录兜底（A4a）**：`_capability_catalog()` 按优先级取第一个非空来源：`project.yaml capabilities.agents`（`source: override, confidence: high`，`axes/session/notes` 原样生效）→ surfaces 技能 frontmatter（`frontmatter, medium`）→ README/技能文档中标题含 Agent/Agents/能力/Tools/工具 的段落列表项（`guessed, low`；工具段落的列表项只并入 `tools`）→ 无来源时 `source: none`、`axes=[]`、`coverage=null`。`trusted_scenarios` 只收 override/frontmatter 声明的场景，`validate_tasks` 的 `unknown_scenario` 改用该集合，避免 README 推断名误伤任务；target `session` 配置仍只用于会话能力判断，不推断 Agent 名。前端生成弹窗对 guessed 目录显示「推断」徽标与提示，目录为空时提示「补充 capabilities 后可生成覆盖报告」。

---

## 8. 数据模型（SQLite）

| 表 | 关键字段 |
|---|---|
| `project` | id, name, root, manifest_json, created_at |
| `target` | id, project_id, type, lifecycle, config_json, status |
| `taskset` | id, project_id, name, path, task_count |
| `task` | id, taskset_id, payload_json, requires_json |
| `run` | id, project_id, taskset_id, target_id, status, started_at, ended_at, budget_json, taskset_version_id, taskset_hash, taskset_name, taskset_version, gate_config_json, trials |
| `taskset_version` | id, project_id, taskset_name, version, content_hash, task_count, content, source, note, created_at；`UNIQUE(project_id, taskset_name, content_hash)` 与 `UNIQUE(project_id, taskset_name, version)` |
| `task_result` | id, run_id, task_id, status, answer, latency_ms, usage_json |
| `check` | id, task_result_id, name, dimension, weight, passed, skipped, skip_reason, evidence, expected, actual |
| `candidate` | id, run_id, fingerprint, title, category, status, payload_json |
| `artifact` | id, run_id, kind, path, sha256 |
| `event` | id, run_id, seq, type, payload_json, created_at |

`fingerprint` 唯一索引，用于候选去重。

`taskset_version` 是内容寻址的不可变快照：`content` 为原始 UTF-8 文本，`content_hash = sha256(原始字节)`；`.jsonl` 仍是编辑源，保存/开始评测时自动去重生成版本。`run` 的六列（`taskset_version_id / taskset_hash / taskset_name / taskset_version / gate_config_json / trials`）在创建时写入后不可变，worker 优先按快照执行；旧 run 这些列为空，回退按路径读文件。迁移由 `PRAGMA table_info` 守卫，旧库启动即自动补齐并回填 `taskset_name`。`trials` 为 P3-A4b 稳定性重复（1..3，默认 1），报告聚合见 `docs/eval-depth-and-self-evolution.md` §4.4.2。

---

## 9. 前端设计

| 页面 | 关键交互 |
|---|---|
| 项目列表 | 添加本地路径或已运行地址；显示 manifest 摘要 |
| 连接配置 | 选 `external` / `managed`；managed 填启动命令；显示启动日志与健康状态 |
| 任务集 | 上传 / 编辑 JSONL；版本徽标（clean / 已修改 / 已删除 / 无快照）、快照历史、版本对比、按版本重跑 |
| 评测运行 | SSE 实时进度条、逐任务结果、skipped 显式区分 |
| 建议中心 | 证据链、diff 预览、「影子重跑验证」按钮、验证前后对比 |

状态管理用 Pinia；API 层统一封装 SSE 与错误码。

---

## 10. 安全设计

| 风险 | 措施 |
|---|---|
| SSRF | 默认仅允许 localhost / 私网；屏蔽云元数据地址；新地址首次使用需确认 |
| 命令注入 | 数组参数 + `shell=False` + 可执行白名单 + 限定 cwd |
| 路径穿越 | `resolve()` 前缀校验、符号链接检查、`deny_paths` |
| 密钥泄露 | keyring / env 注入；API 仅返回「已配置」；日志脱敏 |
| 提示注入 | SUT 输出视为不可信；judge prompt 分段隔离；judge 只输出结构化 JSON 并校验 |
| 成本失控 | 每 run 上限（token / 时长 / 任务数）；超限终止并标 `aborted_budget` |
| 进程泄漏 | 进程组统一回收；run 结束强制清理 |

---

## 11. 里程碑

| 里程碑 | 交付 | 验收标准 | 状态 |
|---|---|---|---|
| M0 | 内核移植、`TargetAdapter`、native adapter、P1/P2 | 移植后原测试全绿；native 报告与改造前逐字段一致 | 完成 |
| M1 | `http_openai`、JSONL 任务集、评测与报告（CLI） | 对第一个项目已运行 agent 跑通 5 条任务，报告含 skipped | 完成 |
| M2 | FastAPI + SSE + 前端 5 页 | 浏览器完成「选项目 → 跑评测 → 看报告 → 看建议」 | 完成（`npm run build` 通过） |
| M3 | `process_http` + 只读 surface 扫描 + 证据驱动的建议与 diff | 一条命令拉起本地 agent、评测并产出只读 diff | 完成 |
| M4 | 证据挖掘 + 候选生命周期 + 影子重跑 + RAG 经验库 + MCP Server | 候选经影子重跑证实；有/无 RAG 消融对比数据 | 完成 |

当前回归基线：`pytest` 472 passed / 1 skipped；前端 `vitest` 7 passed、`vue-tsc --noEmit && vite build` 通过。

---

## 12. 测试策略

| 层级 | 内容 |
|---|---|
| 单元 | `connectors` 用本地假服务器（`http.server` / `httpx.MockTransport`）；`scanner` / `diff` / `safety` 用临时目录 fixture |
| 集成 | native adapter 跑移植过来的现有 eval 用例；`process_http` 用 `python -m http.server` 作为假目标 |
| 契约 | `report_payload` 快照测试，确保只增不改 |
| 安全 | 越界路径、`shell` 注入字符、SSRF 地址列表的负向用例 |
| 前端 | Vitest 组件测试；SSE 用 mock 事件流 |

所有新增测试不得依赖外部网络与真实 LLM（judge 用 stub）。

---

## 13. 开发规范

- Python 3.12，类型注解齐全，`from __future__ import annotations`。
- 新增模块不得反向依赖 `evolva/web`；`connectors` 与 `project` 保持无 Web 依赖。
- 移植自 Evolva 的内核文件保持原样；适配改动集中在少数注入点（`harness` / `scorers` / `cli` / `storage`）。
- 所有对外 JSON 遵循「只增字段、不改语义」。
- 提交粒度按 patch 项拆分，P1/P2 单独提交，便于回滚。

---

## 14. 风险与应对

| 风险 | 应对 |
|---|---|
| 内核与自研层边界被破坏导致升级困难 | 内核文件保持原样，适配集中在少数注入点；回滚按文件整体替换 |
| 外部目标无 trace，评分维度缩水 | 报告同时给出「可达维度得分」与「不可达维度清单」，前端明示 |
| 本地进程启动慢/不稳定 | 健康检查超时 + 明确错误码；失败不阻断其他 target |
| LLM judge 不稳定 | judge 温度 0、结构化输出校验、失败降级为人工复核标记 |
| 候选效果不可复现 | 影子重跑固定同一任务集与随机种子，记录前后快照 |

---

## 15. 附：评测流水线 LoopSpec（草案）

```json
{
  "id": "health_check",
  "name": "Agent 评测",
  "trigger": {"type": "manual"},
  "phases": [
    {"id": "scan",     "type": "tool", "action": "project.scan"},
    {"id": "prepare",  "type": "tool", "action": "taskset.prepare"},
    {"id": "eval",     "type": "tool", "action": "eval.run"},
    {"id": "score",    "type": "tool", "action": "eval.score"},
    {"id": "gate",     "type": "gate", "action": "eval.gate"},
    {"id": "mine",     "type": "tool", "action": "evidence.mine"},
    {"id": "propose",  "type": "tool", "action": "candidate.propose"},
    {"id": "verify",   "type": "tool", "action": "candidate.verify_shadow"},
    {"id": "export",   "type": "tool", "action": "candidate.export"}
  ],
  "execution_limits": {"max_seconds": 1800, "max_cost_usd": 1.0}
}
```

---

## 16. 附录 A：关键 patch 示意

> 以下为改造意图示意，不替代实际代码；落地时以 P1–P8 清单为准。

### A.1 `eval/harness.py` — 注入 TargetAdapter

```python
# before
self.agent = EvolvaAgent(config, assume_yes=assume_yes)
...
result = self.agent.chat(task.prompt)
...
ScorerContext(agent=self.agent)

# after（EASE）
self.target = target or EvolvaTargetAdapter(config, assume_yes=assume_yes)
self.agent = getattr(self.target, "agent", None)     # 仅 native 路径非 None
...
traj = self.target.run(RunRequest(task_id=task.id,
                                  messages=[{"role": "user", "content": task.prompt}]))
...
ScorerContext(agent=self.agent, target=self.target, trace=traj.trace)
```

### A.2 `eval/scorers.py` — skipped 语义

```python
# before（示意）：无 agent 时直接判失败
if ctx.agent is None:
    return ScoreCheck(..., passed=False)

# after（EASE）：能力缺失 → skipped，不计入分母
if ctx.trace is None:
    return ScoreCheck(..., passed=False, skipped=True,
                      skip_reason="target has no trace capability")
```

`ScoreReport.score` 修改要点：

```python
denom = sum(c.weight for c in checks if not c.skipped)
score = None if denom == 0 else sum(c.weight for c in checks
                                    if c.passed and not c.skipped) / denom
```

### A.3 `agent/dream.py` — 用 EvidenceBundle 替代 agent

```python
# before
def __init__(self, agent, dreams_dir): ...
    traces = self.agent.tracer...
    reports = self.agent.config.eval_results_dir

# after（EASE）
def __init__(self, agent=None, dreams_dir=None, *, evidence: EvidenceBundle | None = None):
    self.evidence = evidence or EvidenceBundle.from_agent(agent)
    ...
    traces = self.evidence.traces
    reports = self.evidence.eval_reports
```

```python
# _promote_candidate：外部目标只导出，不写回
if Capability.WRITE_CONFIG not in self.target_caps:
    return self.export_change(candidate)      # 写 .evolva/outbox/
```

### A.4 `agent/evolution_analyzer.py` — 归一化轨迹

```python
# before：只吃 Evolva 内部 trace
analyze(traces: list[dict]) -> list[Proposal]

# after（EASE）：先归一化，缺 trace 时降级
normalized = normalize_trace(traj)            # answer / tool_calls / failed_tools
proposals = analyze_normalized(normalized)    # 无 trace → 仅做答案质量与失败工具分析
```

---

## 17. 附录 B：演示与验收清单

### B.1 演示命令（当前 M2/M3）

```bash
# 0. 环境
python -m pip install -e ".[dev,web]"

# 1. 启动 EASE API
evolva serve --port 8787

# 2. 启动前端（另开终端）
cd frontend && npm install && npm run dev
# 浏览器打开 http://127.0.0.1:5173
# 流程：接入项目 → 查看 target / surface → 预览任务集 → 开始评测 → 看建议 diff

# 3. 纯 CLI 复现同一轮评测
before=$(find "$PROJECT_ROOT" -type f -not -path "*/.git/*" -printf "%p %T@\n" | sort | sha256sum)
evolva run --project examples/lowcode-agent/project.yaml \
                --taskset tasksets/lowcode.jsonl --target managed
# 期望：终端打印 passed/failed/skipped/avg_score 与门禁结果
# 报告：~/.ease/projects/lowcode-agent/reports/<run>.json
# 建议：~/.ease/projects/lowcode-agent/reports/<run>.suggestions.json
after=$(find "$PROJECT_ROOT" -type f -not -path "*/.git/*" -printf "%p %T@\n" | sort | sha256sum)
[ "$before" = "$after" ] && echo "OK: 源码未被修改"
```

M4 已补：候选生命周期（`PATCH /api/candidates/{id}`）、影子重跑（`POST /api/candidates/{id}/verify`）、outbox 导出（`POST /api/candidates/{id}/export`）、RAG 消融（`POST /api/runs/{id}/ablation`）与 `evolva mcp-server`。2026-11-20 再补：行级 `project scan`（CLI `evolva project scan --project <manifest> [--max-anchors N] [--json]` + `POST /api/projects/{id}/scan`，把 surface 切成确定性章节锚点，建议可直接定位到文件行区间）、在线 target 管理（`POST /api/projects/{id}/targets`、`PATCH/DELETE /api/targets/{id}`、`up/down/health`，同目标单活跃 run）、运行预算（run `budget_json`：max_tasks/max_duration_s/max_total_tokens/max_cost_usd，耗尽后剩余任务 skipped 并正常收尾）、HTTP 重试（429/5xx、尊重 `Retry-After`，SSE 流不重放已消费事件）。任务集持久化（`POST /api/tasksets`/`GET /api/tasksets/{id}`）仍属 P1。2026-11-24 再补：经验修订历史（`experience_version` 追加只读快照表，创建/编辑/合并/恢复各记录一版并去重空编辑；`GET /api/experience/{id}/versions`、`.../versions/compare?from=&to=`、`.../versions/{version_id}`、`POST .../restore`；前端经验库详情带修订历史与「查看/对比当前/恢复」）。2026-12-02 再补：A4b 稳定性重复（`POST /api/runs` 可选 `trials: 1..3`，任务级 `passed` 要求全部 trial 通过；报告新增 `trials/pass_rate/score_avg/score_std/flaky` 与 `summary.flaky_tasks`；项目页「高级设置」可配，运行页标记不稳定任务）。

### B.2 验收清单

| # | 检查项 | 通过标准 |
|---|---|---|
| 1 | 内核回归 | `pytest -q` 全绿；native 报告与改造前逐字段一致 |
| 2 | 两种连接方式 | external 与 managed 产出的报告结构完全一致 |
| 3 | skipped 语义 | 无 trace 目标下，trace 类检查全部 skipped，`score` 不被拉低 |
| 4 | 报告契约 | 快照测试通过；新增字段不影响旧解析 |
| 5 | SSE | 断线重连后不丢事件、不重复 |
| 6 | 进程回收 | managed 结束后无残留进程（`pgrep` 为空） |
| 7 | 默认只读保证 | 评测、影子验证与生成建议前后项目文件哈希一致（B.1 第 3 步） |
| 7b | 写回安全 | 仅 verified 可写；前后 sha 精确校验；先快照后写；回退冲突默认零写入（`ROLLBACK_CONFLICT`） |
| 8 | 影子重跑（M4） | `verify` 返回逐任务前后分数，项目文件哈希不变 |
| 9 | 安全负例 | 越界路径、`; rm -rf` 注入、元数据 IP 均被拒绝 |
| 10 | RAG 消融（M4） | `POST /api/runs/{id}/ablation` 返回有/无经验库的验证通过率与差值 |

### B.3 最终产出物（Definition of Done）

当前已交付：

- `report.json`：含 target 元信息、逐任务检查项与 `score_report`
- `<run>.suggestions.json`：含证据链、类别、风险、置信度、`guidance` 与 unified diff（`writes_back=false`）
- 前端可完整走通「接入 → 配置 → 任务集 → 评测 → 建议」

M4 已交付：

- 候选生命周期（`proposed/accepted/dismissed/verified/rejected/exported`）与影子重跑对比（SQLite + API）
- `cand_xxx.diff`：落 `<ease_home>/projects/<id>/outbox/`
- RAG 经验库（检索 + 消融 `verified_rate_delta`）与 MCP Server（`evolva mcp-server`）
- 前端建议页支持接受/忽略/影子验证/导出、验证明细、相关经验与消融面板；项目经验库页面

受控写回已交付：

- 仅 `verified` 候选可写回；写回前展示文件/行范围/行级 diff，并落 `ease-change-snapshot.v1` 快照
- 写回只接受 Markdown / 纯文本 surface；代码文件（`.ts/.py` 等）在生成期就不产出 diff，写回器再以 `UNSUPPORTED_SURFACE_KIND` 兜底
- 托管目标（`process_http`）写回后自动重跑受影响任务，分数记录在变更详情中
- 外部目标（`http_openai/http_json`）不自动重跑：写回后评测记为 `pending_reload`，需人工重新构建/重启目标，再点「重新评测」（`POST /api/changes/{id}/evaluate`）
- 「变更记录」页支持查看写回文件、行级 diff、前后分数，并按快照回退（默认拒绝覆盖写回后的手动修改）
