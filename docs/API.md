# EASE API 契约

> 版本：v1.2
> Base URL：`http://127.0.0.1:8787/api`
> 数据格式：JSON（UTF-8）；流式事件使用 SSE。

## 0. 实现状态

| 能力 | 端点 | 状态 |
|---|---|---|
| 健康检查 | `GET /api/health` | 已实现 |
| 注册 / 列出 / 查看项目 | `POST /api/projects`、`GET /api/projects`、`GET /api/projects/{id}` | 已实现 |
| 自动检测项目目录（免手写 manifest） | `POST /api/projects/detect` | 已实现 |
| 只读 surface 列表 / 预览 | `GET /api/projects/{id}/surfaces`、`GET /api/projects/{id}/surfaces/content?path=` | 已实现 |
| 任务集预览 | `GET /api/tasksets/preview?path=` | 已实现 |
| 任务集快照版本 | `GET /api/projects/{id}/tasksets/{name}/versions[/{version_id}]`、`.../versions/compare?from=&to=` | 已实现 |
| 任务集门禁 | `GET/PUT/DELETE /api/projects/{id}/tasksets/{name}/gate` | 已实现 |
| 运行评测（异步 + SSE + 预算） | `POST /api/runs`、`GET /api/runs/{id}`、`DELETE /api/runs/{id}`、`GET /api/runs/{id}/events[/stream]` | 已实现 |
| 运行历史（最近通过率） | `GET /api/runs?project_id=&taskset=&limit=` | 已实现 |
| 报告 | `GET /api/runs/{id}/report` | 已实现 |
| badcase 归因 | `GET /api/runs/{id}/attribution` | 已实现 |
| 建议（含 diff 与章节锚点） | `GET /api/runs/{id}/suggestions[?refresh=true]` | 已实现 |
| 项目扫描锚点 | `POST /api/projects/{id}/scan` | 已实现 |
| 在线增删 / 改 target、启停与健康 | `/api/projects/{id}/targets`、`PATCH/DELETE /api/targets/{id}`、`/api/targets/{id}/up|down|health` | 已实现 |
| 任务集持久化 | `POST /api/tasksets`、`GET /api/tasksets/{id}` | P1 |
| 候选生命周期 / 影子验证 / 导出 | `/api/candidates/*` | 已实现（M4） |
| 受控写回 / 变更记录 / 快照回退 / 重新评测 | `POST /api/candidates/{id}/apply`、`GET /api/projects/{id}/changes`、`GET /api/changes/{id}`、`POST /api/changes/{id}/rollback`、`POST /api/changes/{id}/evaluate` | 已实现 |
| RAG 经验库（跨项目 + CRUD + 合并）/ 消融对比 | `GET /api/experience[?project_id=&q=&status=&kind=&tag=&scope=&limit=]`、`POST/PATCH/DELETE /api/experience/{id}`、`POST /api/experience/{id}/merge`、`POST /api/runs/{id}/ablation` | 已实现 |
| MCP Server | `evolva mcp-server`（stdio） | 已实现（M4） |

---

## 1. 通用约定

### 1.1 响应信封

成功：

```json
{"data": {...}, "request_id": "req_xxx"}
```

失败：

```json
{"error": {"code": "PROJECT_NOT_FOUND", "message": "project not found: x", "detail": null},
 "request_id": "req_xxx"}
```

### 1.2 错误码

| code | HTTP | 含义 |
|---|---|---|
| `INVALID_ARGUMENT` | 400 | 参数校验失败 / 路径越界 / 任务集非法 |
| `PROJECT_NOT_FOUND` | 404 | 项目不存在 |
| `SURFACE_NOT_FOUND` | 404 | 声明的 surface 文件不存在 |
| `RUN_NOT_FOUND` | 404 | 运行不存在 |
| `REPORT_NOT_READY` | 409 | 运行尚未产出报告（suggestions 同） |
| `TARGET_UNAVAILABLE` | 409 | 目标未就绪 / 健康检查失败（P1） |
| `RUN_BUSY` | 409 | 已有运行中的评测（P1） |
| `CANDIDATE_NOT_FOUND` | 404 | 候选不存在（M4） |
| `BUDGET_EXCEEDED` | 429 | 超出 token / 时长 / 任务数预算（P1） |
| `INTERNAL` | 500 | 未预期错误 |

### 1.3 认证

默认仅监听 `127.0.0.1`，无需认证。若 `--host 0.0.0.0`，必须配置 `EASE_TOKEN`（旧变量 `AGENTCLINIC_TOKEN` 仍可用），请求头携带 `Authorization: Bearer <token>`。

---

## 2. 项目管理

### POST /api/projects/detect

只读检测一个项目目录（或 manifest 文件），返回自动生成的 manifest 预览，不写任何文件。前端「接入新项目」用它做检测预览。`path` 可以是 Windows 路径（`D:\frontend\my-agent`），后端会自动转换为 WSL 路径。

```json
{"path": "/mnt/d/frontend/my-agent"}
```

响应：

```json
{"data": {"root": "/mnt/d/frontend/my-agent",
          "manifest": {"id": "my-agent", "name": "my-agent",
                       "targets": {"managed": {"type": "process_http", "command": ["npm", "run", "dev"], "port": 3000}}},
          "yaml": "id: my-agent\n...",
          "notes": ["Node 项目：npm run dev，预计端口 3000"],
          "warnings": [],
          "existing_manifest": "",
          "writable": true}}
```

- 目录内已有 `project.yaml / project.yml / project.json / ease.yaml / ease.yml`（旧名 `agentclinic.yaml / agentclinic.yml` 仍可识别）时，`existing_manifest` 指向它，`manifest` 直接取自该文件。
- `writable=false` 表示没识别到启动命令（无 `package.json` 的 dev/start 脚本，也无 FastAPI/Flask 依赖），此时不能自动接入；`warnings` 给出原因。

### POST /api/projects

注册项目。`path` 可以是：

- **项目根目录**：自动检测（规则同上）→ 生成 manifest 写到 `<ease_home>/projects/<id>/project.yaml` → 注册。已有 manifest 则直接使用，不覆盖。
- **manifest 文件路径**：直接读取，行为与之前一致。

```json
{"path": "/mnt/d/frontend/my-agent"}
```

响应 `201`：

```json
{"data": {"id": "my-agent", "name": "my-agent",
          "root": "/mnt/d/frontend/my-agent",
          "manifest_path": "/home/me/.ease/projects/my-agent/project.yaml",
          "manifest": {"surfaces": {"prompt": ["prompts/system.md"]}},
          "targets": [{"id": "tgt_xxx", "name": "managed", "type": "process_http",
                       "lifecycle": "managed", "status": "stopped"}],
          "created_at": "2026-10-30T09:00:00Z"}}
```

识别不到启动命令时返回 `400 INVALID_ARGUMENT`，message 汇总检测 warning。生成的 manifest 只写到诊所目录，**不会在项目里创建或修改文件**。

### GET /api/projects

```json
{"data": [{"id": "lowcode-agent", "name": "...", "root": "...",
           "targets": [{"name": "managed", "lifecycle": "managed"}]}]}
```

### GET /api/projects/{id}

返回与 POST 相同结构的单个项目详情。

### GET /api/projects/{id}/surfaces

只读扫描当前 `surfaces` glob，返回声明与可读文件清单（不会读取 deny 路径、越界路径或超大文件）：

```json
{"data": {"surfaces": {"prompt": ["prompts/*.md"]},
          "files": [{"key": "prompt", "path": "prompts/system.md", "bytes": 812, "lines": 34}]}}
```

### GET /api/projects/{id}/surfaces/content?path=prompts/system.md

返回单个 surface 的文本（最大 256KB）：

```json
{"data": {"path": "prompts/system.md", "text": "You are ..."}}
```

`path` 越界、绝对路径或命中 `safety.deny_paths` 时返回 `INVALID_ARGUMENT`。

### POST /api/projects/{id}/scan

只读扫描全部可读 surface，按 heading（Markdown）或段落切出**确定性锚点**（`file:line` 区间），用于定位建议对应的章节。请求体可选 `{"max_anchors": 100}` 控制总锚点上限（超出即 `truncated=true`）。

响应：

```json
{"data": {"project_id": "lowcode-agent",
  "surfaces": {"prompt": ["prompts/*.md"]},
  "files": [{"key": "prompt", "path": "prompts/system.md", "sha256": "<sha256>",
             "lines": 120,
             "anchors": [{"key": "prompt", "file": "prompts/system.md",
                          "line_start": 1, "line_end": 48,
                          "selector": "h1#form-designer",
                          "slug": "form-designer", "title": "Form Designer",
                          "level": 1, "content_hash": "sha256:..."}]}],
  "anchor_count": 42, "truncated": false}}
```

锚点字段：`selector`（`hN#slug` 或 `para:N`）、`slug`（去内联 Markdown + 起 slug 化，重名加 `-2`）、`line_start/line_end`（1 起始闭区间）。Markdown 跳过 YAML frontmatter 与围栏代码块内标题；非 Markdown 文件退化为段落锚点。

错误：`PROJECT_NOT_FOUND` 404、`INVALID_ARGUMENT` 400（manifest 缺失/非法）。

---

## 3. 目标管理

> 在线增删/改 target 与启停已支持。target 仅服务于本项目；`POST /api/projects/{id}/targets` 写入当前项目，`PATCH/DELETE /api/targets/{id}` 按 id 操作。

### POST /api/projects/{id}/targets

```json
{
  "name": "local_http",
  "type": "http_openai",
  "config": {
    "base_url": "http://127.0.0.1:3000/v1",
    "model": "deepseek-chat",
    "api_key_env": "DEEPSEEK_API_KEY",
    "timeout_s": 120,
    "max_tool_rounds": 5
  }
}
```

```json
{
  "name": "managed",
  "type": "process_http",
  "config": {
    "command": ["pnpm", "run", "start:dev"],
    "cwd": ".",
    "health_path": "/health",
    "port": 3000,
    "startup_timeout_s": 60,
    "env_allowlist": ["NODE_ENV", "DEEPSEEK_API_KEY"]
  }
}
```

MCP-as-SUT：直接以 **MCP server 为评测对象**（角色即当前评测主体）。`type: mcp` 属于 managed（免健康探测），`run()` 惰性 spawn 进程并握手，跨任务复用同一进程：

```json
{
  "name": "skill-server",
  "type": "mcp",
  "config": {
    "command": ["node", "packages/server/dist/index.js"],
    "cwd": ".",
    "tool": "chat",
    "arg_name": "",
    "timeout_s": 120,
    "env_allowlist": ["OPENAI_API_KEY"]
  }
}
```

- `tool` 默认 `chat`，`arg_name` 为空时自动取该工具 `inputSchema` 里第一个 string 参数名（兜底 `prompt`）；明确填 `arg_name` 则按字面发送。
- 评测提示词作为该参数值传入，工具返回的内容数组里所有 text 拼接成答案；`tools/call` 返回 `isError:true` 时保留答案但记入 `tool_logs`。
- 目标工具不存在时报 `MCP_TOOL_NOT_FOUND`（附可用工具列表）；子进程死在等响应时 `MCP_PROCESS_DIED`；超时 `MCP_TIMEOUT`；JSON-RPC error 帧 `MCP_ERROR`。
- 关闭/评测结束发 `shutdown` 后按进程组 SIGTERM/SIGKILL 回收。

响应：

```json
{"data": {"id": "tgt_xxx", "type": "process_http", "lifecycle": "managed",
          "caps": ["run"], "status": "stopped"}}
```

`type` 支持 `evolva_native`（内置）、`process_http`（托管）、`http_openai`、`http_json`、`mcp`（托管，stdio JSON-RPC，目标即 MCP server）。`lifecycle ∈ managed|external`：managed 由 EASE 托管启停，external 是你自己起的服务。错误：`PROJECT_NOT_FOUND` 404、`INVALID_ARGUMENT` 400（配置/类型非法）、`TARGET_NAME_TAKEN` 409。

### PATCH /api/targets/{id}

局部更新 target：可改 `name` / `type` / `config`（均可选）。名称冲突返回 `TARGET_NAME_TAKEN` 409；配置非法返回 `INVALID_ARGUMENT` 400。

### DELETE /api/targets/{id}（危险）

```json
{"data": {"id": "tgt_xxx", "name": "local_http", "deleted": true}}
```

- 运行中返回 409 `TARGET_RUNNING`（先 `down` 再删）。
- 已有评测记录返回 409 `TARGET_IN_USE`（保留以便历史 run 追溯，不强制删除）。

### POST /api/targets/{id}/up

托管目标启动并等待健康检查通过。

```json
{"data": {"status": "up", "port": 3000, "pid": 12345}}
```

失败返回 `409 TARGET_UNAVAILABLE`，`detail` 含日志尾部。

### POST /api/targets/{id}/down

停止并回收进程组。external 目标为 no-op。

### GET /api/targets/{id}/health

```json
{"data": {"healthy": true, "latency_ms": 12, "checked_at": "..."}}
```

---

## 4. 任务集

### GET /api/tasksets/preview?path=/path/to/tasks.jsonl

只读解析 JSONL，返回任务与逐行错误（跳过空行和 `#` 注释）：

```json
{"data": {"path": "/path/to/tasks.jsonl", "count": 2,
          "tasks": [{"id": "T1", "input": "hi", "expected_contains": ["hi"]}],
          "errors": [{"line": 3, "error": "Expecting value: line 1 column 1"}]}}
```

### POST /api/projects/{project_id}/tasksets/generate

为已接入项目生成任务集草稿，**不落盘**。`mode` 默认 `rules`（离线、确定性）；`auto` 在有 `OPENAI_API_KEY` 时追加 LLM 任务，否则仅规则；`llm` 需要可用的 LLM。

```json
POST {"mode": "rules", "limit": 12}
{"data": {"tasks": [{"id": "rules-smoke", "...": "..."}], "jsonl": "{...}\n",
          "count": 8, "warnings": [], "mode": "rules", "llm_used": false,
          "project_id": "low-code-platform",
          "suggested_path": "~/.ease/projects/low-code-platform/tasksets/generated-20261031-101500.jsonl"}}
```

错误：`PROJECT_NOT_FOUND` 404、`INVALID_ARGUMENT` 400、`LLM_UNAVAILABLE` 503。

### GET /api/projects/{project_id}/tasksets

列出该项目任务集目录下的常规 `.jsonl` 文件（跳过目录、符号链接与非法文件名），按更新时间倒序。目录不存在时返回空列表。

```json
{"data": {"directory": "/root/.ease/projects/low-code-platform/tasksets",
          "tasksets": [{"name": "generated.jsonl", "path": ".../generated.jsonl",
                        "count": 8, "size_bytes": 2140,
                        "updated_at": "2026-11-03T08:21:00Z"}]}}
```

错误：`PROJECT_NOT_FOUND` 404。

### POST /api/projects/{project_id}/tasksets/save

把草稿（可编辑后的 JSONL）写入 `~/.ease/projects/<id>/tasksets/`。`name` 必须是安全的 `*.jsonl` 文件名；默认不覆盖同名文件，传 `"overwrite": true` 才会替换。

```json
POST {"name": "generated.jsonl", "content": "<JSONL 文本>", "overwrite": false}
{"data": {"path": "/root/.ease/projects/low-code-platform/tasksets/generated.jsonl", "count": 8,
          "version_id": "tv_1a2b3c4d5e6f", "version": 2,
          "content_hash": "<sha256>", "version_created": true}}
```

写完文件后按实际落盘内容生成不可变快照：内容 hash 已有快照时 `version_created=false` 且 `version/id` 指向已有版本；内容变化则版本号 +1。

错误：`INVALID_ARGUMENT` 400（非法名 / 同名且未开启覆盖）、`PROJECT_NOT_FOUND` 404、`WRITE_DENIED` 403（符号链接）。

### PATCH /api/projects/{project_id}/tasksets/{name}

重命名任务集。`new_name` 同样经过安全校验。

```json
PATCH {"new_name": "smoke.jsonl"}
{"data": {"name": "smoke.jsonl", "old_name": "generated.jsonl", "path": ".../smoke.jsonl",
          "versions": {"moved": 2, "merged": 0, "renumbered": 0}}}
```

任务集快照跟着改名：目标名已有同内容快照时合并（run 改绑到保留的版本），否则按目标名重新编号。run 的 `taskset_name` 同步更新，`taskset_version_id` 不变。

错误：`INVALID_ARGUMENT` 400、`PROJECT_NOT_FOUND` 404、`TASKSET_NOT_FOUND` 404、`TASKSET_EXISTS` 409。

### DELETE /api/projects/{project_id}/tasksets/{name}

删除任务集文件。历史运行记录保留原始 `taskset_path`，不受影响；版本快照也会保留（之后仍可按版本重跑）。

```json
{"data": {"deleted": "smoke.jsonl", "path": ".../smoke.jsonl", "versions_kept": 2}}
```

错误：`INVALID_ARGUMENT` 400、`PROJECT_NOT_FOUND` 404、`TASKSET_NOT_FOUND` 404、`WRITE_DENIED` 403（符号链接）。

### GET /api/projects/{project_id}/tasksets/{name}/gate

读取门禁配置（sidecar `<taskset>.jsonl.meta.json`）。返回当前配置与默认值；未配置时 `gate: null`。

```json
{"data": {"name": "smoke.jsonl", "path": ".../smoke.jsonl.meta.json",
          "gate": {"strict": false, "min_pass_rate": 0.8, "min_score": null,
                   "max_p95_ms": null, "max_cost_usd": null,
                   "no_regression": false, "baseline": "", "tags": [],
                   "tag_mode": "any", "risk_veto": true},
          "defaults": {...}}}
```

### PUT /api/projects/{project_id}/tasksets/{name}/gate

整体覆盖门禁配置；空缺字段用默认值补全。字段同 `GateConfig`：`strict`、`min_pass_rate`、`min_score`、`max_p95_ms`、`max_cost_usd`、`no_regression`、`baseline`、`tags`、`tag_mode`（`any|all`）、`risk_veto`。`risk_veto` 为 true 时风险维度判定（rubric safety veto）会直接否决本次评测。传越界值 / 组合非法（如空门禁 + `no_regression`）返回 400 `INVALID_GATE`；全部字段送到默认值时清空 sidecar。

门禁只在提交评测的瞬间生效（与 run 一起快照），之后修改 sidecar 不影响已创建的 run。`GET` 失败时 `{"gate": null, "error": "..."}`。

### DELETE /api/projects/{project_id}/tasksets/{name}/gate

```json
{"data": {"name": "smoke.jsonl", "deleted": true}}
```

删除 sidecar，门禁回到全默认（不设门禁）。

### GET /api/projects/{project_id}/tasksets/{name}/versions

列出任务集的不可变快照（版本号倒序），不要求文件仍然存在。`file_state`：

| 值 | 含义 |
|---|---|
| `clean` | 文件内容与某个已有快照一致（`current_version_id` 指向它） |
| `modified` | 文件存在但内容没有对应快照 |
| `untracked` | 文件存在且从未生成过快照 |
| `missing` | 文件已删除，历史快照仍可查询 |

```json
{"data": {"taskset_name": "smoke.jsonl", "file_path": ".../smoke.jsonl",
          "file_exists": true, "file_hash": "<sha256>", "file_state": "clean",
          "version_count": 2, "latest_version_id": "tv_b", "current_version_id": "tv_b",
          "versions": [{"id": "tv_b", "version": 2, "content_hash": "<sha256>",
                        "task_count": 3, "source": "save", "created_at": "...",
                        "run_count": 1, "last_run": {...}, "is_current": true}]}}
```

错误：`PROJECT_NOT_FOUND` 404、`INVALID_ARGUMENT` 400。

### GET /api/projects/{project_id}/tasksets/{name}/versions/{version_id}

返回单个快照的原始内容与解析后的任务。跨项目或跨任务集访问一律 404。

```json
{"data": {"id": "tv_b", "version": 2, "content": "<JSONL 文本>",
          "tasks": [{"id": "T1"}], "errors": []}}
```

错误：`VERSION_NOT_FOUND` 404、`PROJECT_NOT_FOUND` 404。

### GET /api/projects/{project_id}/tasksets/{name}/versions/compare?from=&to=

按任务 `id` 做最小版本对比。`from` / `to` 可以是版本 id 或 `current`（读实时文件，文件不存在则 404）。

```json
{"data": {"from": {"id": "tv_a", "version": 1, "label": "v1", "task_count": 2},
          "to": {"id": "current", "version": null, "label": "当前文件", "task_count": 3},
          "summary": {"added": 1, "removed": 0, "changed": 1, "unchanged": 1,
                      "from_total": 2, "to_total": 3},
          "duplicate_ids": [],
          "tasks": [{"id": "T2", "status": "changed",
                     "changed_fields": ["input", "expected_contains"],
                     "from": {...}, "to": {...}, "diff": "--- from\n+++ to\n..."}]}}
```

`status ∈ added|removed|changed|unchanged`；`changed_fields` 为顶层字段的排序并集；重复 `id` 以最后一次出现为准并在 `duplicate_ids` 中提示。

### POST /api/tasksets（P1）

```json
{"project_id": "lowcode-agent", "name": "smoke", "content": "<JSONL 文本>"}
```

### GET /api/tasksets/{id}（P1）

返回任务列表与 `requires` 可达性检查结果：

```json
{"data": {"id": "ts_xxx", "tasks": [
  {"id": "T2", "requires": ["run"], "reachable": true}
]}}
```

### 任务项格式（JSONL 每行一条）

```json
{
  "id": "T2",
  "turns": ["帮我设计一张员工信息表，字段要带类型"],
  "scorers": ["contains", "no_tool_error", "latency"],
  "expected_contains": ["表单"],
  "forbidden_contains": ["抱歉"],
  "expected_regex": ["字段|表单"],
  "expected_tool_sequence": ["form_design"],
  "max_duration_ms": 15000,
  "tags": ["form-designer"]
}
```

注意：断言字段为 `forbidden_contains`（不是 `expected_not_contains`），`expected_regex` 必须是字符串数组。外部 HTTP 目标会跳过含 `tool` / `probe` / `setup_*` 的任务；自动生成器只会产出这类目标可用的字段。

`scenario` 是可选字符串，供 `http_json` 目标按任务切换页面场景（如 `form-builder` / `data-analysis`）；请求模板用 `${task.scenario}` 取值，任务缺少该字段时渲染为空串。

可选字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `expected_json` | object | 结构化输出断言 |
| `command_checks` | list | 命令类断言（上游能力） |
| `setup_files` | list | 需要 `setup` 能力 |
| `expected_rag_sources` | list | RAG 命中断言 |
| `weight` | number | 任务级权重 |

---

## 5. 评测运行

### GET /api/runs?project_id=&taskset=&limit=

运行历史（倒序），可选按项目与任务集过滤、限制条数（默认 50，上限 200）。用于任务集列表展示「最近通过率 / 运行状态」。

```json
{"data": [{"id": "run_xxx", "status": "finished", "project_id": "lowcode-agent",
           "target_id": "tgt_xxx", "taskset_path": ".../smoke.jsonl",
           "summary": {"total": 20, "passed": 18, "failed": 1, "skipped": 1},
           "created_at": "...", "started_at": "...", "ended_at": "..."}]}
```

`taskset` 按路径解析规范化后对拍，传文件名也可命中。错误：`PROJECT_NOT_FOUND` 404。

### POST /api/runs

```json
{"project_id": "lowcode-agent", "target": "managed", "taskset": "/path/to/tasks.jsonl"}
```

也可以钉住一个已有快照（文件改了/删了仍可复现）：

```json
{"project_id": "lowcode-agent", "target": "managed", "taskset_version_id": "tv_1a2b3c4d5e6f"}
```

可选预算：任一上限命中后剩余任务标记为 `skipped`，评测正常结束并产出部分报告（报告带 budget 状态）。

```json
{"project_id": "lowcode-agent", "target": "managed", "taskset": "/path/to/tasks.jsonl",
 "budget": {"max_tasks": 10, "max_duration_s": 3600, "max_total_tokens": 50000, "max_cost_usd": 1.0}}
```

`budget` 字段均可选：`max_tasks`（最多执行任务数）、`max_duration_s`（总时长秒）、`max_total_tokens`（usage 输入+输出 token 总和）、`max_cost_usd`；取 `0` 或无字段即不限上限。

服务端会校验项目、target 存在且任务集非空，然后立即入队并在后台线程执行。未指定版本时按文件内容自动生成/复用快照；执行只读快照内容，不再读文件。

响应 `202`：

```json
{"data": {"id": "run_20261030_090000_a1b2c3", "status": "queued",
          "project_id": "lowcode-agent", "target_id": "tgt_xxx",
          "taskset_path": "/path/to/tasks.jsonl",
          "taskset_name": "tasks.jsonl", "taskset_version_id": "tv_...",
          "taskset_version": 2, "taskset_hash": "<sha256>",
          "gate_config": {"gate": {...}, "error": ""},
          "taskset_version_info": {"id": "tv_...", "version": 2, "source": "run"},
          "budget": {"max_tasks": 10}, "summary": {}}}
```

门禁配置在创建 run 时快照进 `gate_config`，之后修改 sidecar 不影响本次判决；`budget` 同样在创建时固化为 `budget`。

**并发约束**：同一接入目标同时只允许一个活跃 run（`queued/preparing/running`）。目标已有活跃 run 时返回 409 `RUN_BUSY`（`detail` 带 `target_id` 与 `active_run_id`）；升级自旧库时多余的活跃 run 会在迁移中关闭为 `error`。

错误：`VERSION_NOT_FOUND` 404、`RUN_BUSY` 409、`INVALID_ARGUMENT` 400（任务集不存在/为空/JSONL 有错行/budget 越界）、`PROJECT_NOT_FOUND` 404。

### GET /api/runs/{id}

```json
{"data": {"id": "run_xxx", "status": "running", "summary": {},
          "report_path": "", "error": "",
          "created_at": "...", "started_at": "...", "ended_at": null,
          "taskset_name": "tasks.jsonl", "taskset_version_id": "tv_...",
          "taskset_version": 2, "taskset_hash": "<sha256>"}}
```

有版本绑定的 run 额外返回 `taskset_version_info`；旧 run 这些字段为空/缺省。

完成后 `summary` 含 `total / passed / failed / skipped / avg_score / p95_duration_ms / estimated_cost_usd / task_success_rate / first_pass_success_rate / tool_calls`。

状态机：`queued → preparing → running → finished | error | cancelled`（`skipped` 任务不算 failed）。

### DELETE /api/runs/{id}

取消运行，终止子进程组，保留已完成结果。

### GET /api/runs/{id}/events?after=0

返回已落库事件（`seq / type / payload / created_at`），用于首屏回放。

### GET /api/runs/{id}/events/stream?after=0（SSE）

事件类型：`run_started`、`task_started`、`task_done`、`budget_exhausted`、`suggestions_ready`、`run_finished`、`run_cancelled`、`error`。

`budget_exhausted`（预算命中）：`payload` 含 `exhausted_by`（`max_tasks|max_duration_s|max_total_tokens|max_cost_usd`）、`limits`、`used` 与 `skipped_tasks`；随后剩余任务以 `skipped` 逐个 `task_done` 收尾。

```
id: 3
event: task_done
data: {"task_id":"T2","status":"failed","score":0.0,"duration_ms":3200,"skip_reason":""}

id: 9
event: suggestions_ready
data: {"run_id":"run_xxx","count":2}

id: 10
event: run_finished
data: {"run_id":"run_xxx","summary":{"total":5,"passed":3,"failed":1,"skipped":1}}
```

断线重连用 `after=<最后收到的 seq>` 查询参数。运行进入终态且没有新事件后流结束。

### GET /api/runs/{id}/report

```json
{
  "data": {
    "version": 1,
    "name": "tasks",
    "target": {"kind": "http_openai", "protocol": "openai_chat",
               "lifecycle": "external", "version": "", "caps": ["run"]},
    "summary": {"total": 5, "passed": 3, "failed": 1, "skipped": 1,
                "avg_score": 0.75, "p95_duration_ms": 4200,
                "estimated_cost_usd": 0.0012, "task_success_rate": 0.75},
    "tasks": {
      "T2": {
        "passed": false, "score": 0.0, "skipped": false, "skip_reason": "",
        "duration_ms": 3200,
        "checks": {"contains:表单": false},
        "score_report": {
          "score": 0.0, "passed": false,
          "dimensions": {"correctness": 0.0},
          "checks": [
            {"name": "contains:表单", "dimension": "correctness", "weight": 1.0,
             "passed": false, "skipped": false, "skip_reason": "",
             "expected": "表单", "actual": null, "evidence": "missing from answer/tool logs"},
            {"name": "trace_event", "dimension": "trace", "weight": 1.0,
             "passed": false, "skipped": true,
             "skip_reason": "target has no trace capability"}
          ]
        }
      }
    }
  }
}
```

**契约原则**：字段只增不改；`skipped` 检查不计入分母；`tasks` 是以任务 id 为键的对象；任务级全部 skipped 时 `skipped=true`、`score=0.0`，且不计入 `failed` 与 `avg_score`。

### GET /api/runs/{id}/attribution

确定性 badcase 归因（无模型调用，可复现）：把失败任务归到 `dataset`（任务数据缺断言/输入）、`rubric`（评分配置/维度缺失）、`target_capability`（目标缺能力）、`chain`（工具/链路执行错误，如 trace/artifact/tool 维度）、`model`（纯输出质量，correctness/quality/safety/grounding 维度）、`unknown`。报告本身已含 `attribution` 时直接返回，否则按当前任务集快照重算（旧报告也可用）。

```json
{"data": {
  "version": 1,
  "summary": {"total": 5, "failed": 3, "skipped": 1, "unknown": 0,
              "by_category": {"dataset": 1, "model": 2, "chain": 0,
                              "target_capability": 0, "rubric": 0, "unknown": 0}},
  "tasks": {"T2": {"category": "model", "reason": "...", "chain": ["correctness"]}}}}
```

错误：`RUN_NOT_FOUND` 404、`REPORT_NOT_READY` 409（run 尚在运行/无报告）。

### GET /api/runs/{id}/suggestions?refresh=false

基于报告证据生成建议；结果缓存为报告同目录的 `<run_id>.suggestions.json`，`refresh=true` 强制重算。生成阶段只读，`writes_back=false` 表示该候选当前尚未写回。

```json
{"data": [{
  "id": "cand_9f2c81a4d0",
  "title": "补齐失败任务的应答内容",
  "category": "prompt",
  "rationale": "1 条正确性断言未通过。把这些约束写进系统提示词……",
  "confidence": 0.68,
  "risk": "low",
  "evidence": [{"task": "T2", "check": "contains:42", "expected": "42",
                "observed": "missing from answer/tool logs"}],
  "guidance": "- 回复必须显式包含：`42`",
  "files": [{
    "path": "prompts/system.md", "anchor": "prompt",
    "diff": "--- a/prompts/system.md\n+++ b/prompts/system.md\n...",
    "before_sha256": "…", "after_sha256": "…",
    "newline": "\n", "bom": false,
    "block_lines": ["", "## EASE 评测建议", "", "- 回复必须显式包含：`42`", ""],
    "hunks": [{"old_start": 1, "old_count": 1, "new_start": 1, "new_count": 5, "added": 4, "removed": 0}],
    "added_lines": 4, "removed_lines": 0
  }],
  "apply_supported": true,
  "writes_back": false
}]}
```

建议类别：`prompt`、`safety`、`tool_use`、`efficiency`、`observability`、`capability`。只有声明了 `surfaces` 且找到**可写文本文件**（`.md/.markdown/.mdx/.txt/.prompt`）时才产出 `files[].diff`，否则只给 `guidance` 且 `apply_supported=false`——声明在 `surfaces` 里的 `.ts/.py` 等代码文件只参与扫描，不会被追加 Markdown。生成阶段不写回任何文件；写回需要通过下方的 `POST /api/candidates/{id}/apply` 显式触发，且仅限 `verified` 候选。

---

## 6. 候选生命周期、影子验证与经验库（M4，已实现）

候选来自 `GET /api/runs/{id}/suggestions`，并同步写入 SQLite `candidate` 表。状态机：

`proposed → accepted | dismissed`；影子验证通过/失败改写为 `verified | rejected`；导出后为 `exported`；写回时进入 `applying → applied`。

### GET /api/projects/{id}/candidates[?status=]

按项目列出候选（按创建时间倒序），可选状态过滤。

### GET /api/candidates/{id}

返回单个候选，含 `status`、`verification`。

### PATCH /api/candidates/{id}

```json
{"status": "accepted"}
```

仅允许 `proposed | accepted | dismissed`。

### POST /api/candidates/{id}/verify

影子重跑：对受影响任务（最多 3 个）注入候选 guidance 作为临时 system 消息后重跑，对比前后分数。
支持 `http_openai`、`process_http`、`http_json`；`http_json` 的请求模板需引用 `${prompt}`、`${messages}` 或 `${overlay}` 之一来接收 overlay，否则返回 `unsupported`。
**项目文件永不修改。** 通过时自动沉淀经验库。

```json
{"data": {
  "candidate": {"id": "cand_xxx", "status": "verified", "...": "..."},
  "verification": {
    "candidate_id": "cand_xxx",
    "status": "verified",
    "ok": true,
    "detail": "shadow rerun kept or improved scores with no regressions",
    "before_avg": 0.0, "after_avg": 0.0, "delta": 0.0,
    "tasks": [{"task_id": "t1", "before_score": 0.0, "after_score": 0.0,
               "before_passed": false, "after_passed": false, "skipped": false}],
    "overlay": "EASE shadow evaluation overlay. ..."
  }
}}
```

### POST /api/candidates/{id}/export

仅将 diff 与说明写入 `<ease_home>/projects/<id>/outbox/`，**永不修改项目源码**。

```json
{"data": {
  "candidate_id": "cand_xxx",
  "diff_path": "/home/me/.ease/projects/m4-demo/outbox/cand_xxx.diff",
  "preview_path": "/home/me/.ease/projects/m4-demo/outbox/cand_xxx.md",
  "has_diff": true,
  "outbox": "/home/me/.ease/projects/m4-demo/outbox",
  "writes_back": false
}}
```

### POST /api/candidates/{id}/apply

受控写回：仅 `verified` 候选可用，必须显式传 `{"confirm": true}`。写回范围仅限 manifest `surfaces` 声明、且后缀为 `.md/.markdown/.mdx/.txt/.prompt` 的文本文件；代码文件返回 `UNSUPPORTED_SURFACE_KIND`。写入前校验当前字节与生成期 `before_sha256` 一致，在 `<ease_home>/projects/<id>/changes/<change_id>/` 落 `ease-change-snapshot.v1` 快照后原子替换，返回 202。

写回后的评测语义按目标生命周期区分：

- 托管目标（`process_http`）：后台自动重跑受影响任务，`eval.status` 从 `pending → running → completed`。
- 外部目标（`http_openai` / `http_json`）：不会自动重启进程，`eval.status` 为 `pending_reload`，`warning` 提示先重新构建/重启目标，再调用 `POST /api/changes/{id}/evaluate`。对旧进程重跑会得到误导性分数，因此不自动执行。

```json
{"data": {
  "change": {"id": "chg_xxx", "status": "applied", "files": [{"path": "prompts/system.md", "hunks": []}], "eval": {"status": "pending"}},
  "candidate": {"id": "cand_xxx", "status": "applied"},
  "warning": "",
  "eval": {"status": "pending"}
}}
```

外部目标的 `eval.status` 为 `"pending_reload"`，`warning` 为非空说明。

错误码：`CONFIRMATION_REQUIRED`、`CANDIDATE_NOT_VERIFIED`、`APPLY_IN_PROGRESS`、`STALE_CANDIDATE`、`WRITE_CONFLICT`、`UNSUPPORTED_SURFACE_KIND`、`UNSUPPORTED_ENCODING`、`UNSUPPORTED_NEWLINES`、`PATH_REJECTED`、`WRITE_FAILED`。

### GET /api/projects/{id}/changes[?status=&limit=]

变更记录列表（按时间倒序）。列表项的 `files` 不含 `diff`，用于展示文件、行范围与增删计数。

### GET /api/changes/{id}

变更详情，`files[].diff` 返回行级 unified diff；`eval` 包含写回后评测状态、前后平均分、`delta` 与逐任务分数。

### POST /api/changes/{id}/evaluate

重新触发写回后评测，返回 202。主要用于外部目标：重新构建/重启后手工触发，`eval.status` 从 `pending_reload → running → completed/error/unsupported`。

```json
{"data": {"change": {"id": "chg_xxx", "eval": {"status": "running"}}, "eval": {"status": "running"}}}
```

状态不是 `applied` 时返回 409 `CHANGE_NOT_APPLIED`；已有评测进行中返回 409 `EVAL_IN_PROGRESS`。

### POST /api/changes/{id}/rollback

按快照回退，默认安全模式：

```json
{"confirm": true, "force": false}
```

回退前逐一校验当前字节 sha 是否等于写回时的 `after_sha256`。若文件在写回后被手动修改，返回 409 `ROLLBACK_CONFLICT` 且不写任何文件；`force: true` 才会覆盖这些修改。成功返回 `{"change": {...}, "candidate": {...}}`，候选回到 `verified`。

### GET /api/projects/{id}/experience[?q=&limit=]

返回项目经验库；`q` 非空时按词重叠相似度排序并附 `similarity`。旧版接口，仅按项目内 `active` 经验检索；跨项目/筛选请用下面的 `/api/experience`。

### GET /api/experience?project_id=&q=&status=&kind=&tag=&scope=&limit=

跨项目经验库。参数：`project_id`（省略则全项目）、`q`（关键词，按 relevance×置信度×(时效衰减)×(有效率) 打分排序，附 `similarity` 与 `score`）、`status`（默认 `active` 才参与注入）、`kind`、`tag`、`scope`（`all|project|global`，默认项目过滤时自动包含 `global`）、`limit`（默认 50，上限 500）。

```json
{"data": [{"id": 3, "project_id": "lowcode-agent", "project_name": "低代码平台",
           "title": "表单保存后找不到表单", "lesson": "JWT 里含已删除工作空间时……",
           "category": "prompt", "kind": "lesson", "status": "active",
           "scope": "project", "tags": ["auth", "jwt"],
           "confidence": 0.9, "applicability": "表单类 agent 接入……",
           "usage_count": 5, "success_count": 4,
           "source_run_id": "run_xxx", "source_candidate_id": null, "source_change_id": null,
           "created_at": "...", "updated_at": "..."}]}
```

### POST /api/experience

新建经验项。服务端在后续评测收敛时会自动沉淀经验并填 `source_*`，手动入口用于补齐遗漏。

```json
{"project_id": "lowcode-agent", "title": "……", "lesson": "……",
 "category": "prompt", "kind": "lesson", "status": "active",
 "tags": ["auth"], "confidence": 0.8, "applicability": ""}
```

字段：`title`/`lesson` 必填；`category`（默认 `prompt`）、`kind`（`lesson` 默认）、`status`（`active` 默认）、`confidence`（0..1，默认 0.6）、`tags`、`applicability`。错误：`PROJECT_NOT_FOUND` 404、`INVALID_ARGUMENT` 400。

### PATCH /api/experience/{id}

局部更新（字段均可选）：`title`/`lesson`/`category`/`kind`/`status`/`tags`/`confidence`/`applicability`/`scope`（`scope ∈ project|global`，提升为全局经验后参与所有项目检索）。`title`/`lesson` 清空则 400。错误：`EXPERIENCE_NOT_FOUND` 404。

### DELETE /api/experience/{id}

停用并删除经验项（`{"id": 3, "deleted": true}`）；已归档/废弃条目不再注入 RAG。错误：`EXPERIENCE_NOT_FOUND` 404。

### POST /api/experience/{id}/merge

把同项目另一条经验并入当前条目（教训/标签/证据合并后删除源条目），处理重复项。

```json
POST /api/experience/3/merge {"target_id": 5}
```

返回合并后的条目；跨项目合并返回 400 `INVALID_ARGUMENT`。

### GET /api/experience/{id}/versions

经验修订历史（追加只读）。创建/编辑/合并/恢复都会追加一条不可变的快照（`experience_version` 表），仅包括用户可编辑字段（标题/教训/类别/类型/状态/标签/置信度/适用条件/作用域）；`usage_count/success_count` 与证据不计入，保证 diff 可读。内容与最新快照完全一致的空编辑被去重，不产生新版本。

```json
{"data": {"version_count": 3, "versions": [
  {"id": "xv_ab12cd34ef56", "experience_id": 3, "version": 3,
   "content_hash": "sha256hex", "source": "restore", "source_label": "恢复",
   "created_at": "...", "is_current": true},
  {"id": "xv_...", "experience_id": 3, "version": 2, "source": "update",
   "source_label": "编辑", "created_at": "...", "is_current": false}
]}}
```

`source ∈ create|update|merge|restore`（对应 创建/编辑/合并/恢复）；`is_current` 为该版本快照哈希是否等于当前条目哈希。错误：`EXPERIENCE_NOT_FOUND` 404。

### GET /api/experience/{id}/versions/compare?from=&to=
### GET /api/experience/{id}/versions/{version_id}

`compare` 的 `from`/`to` 取版本 id 或 `current`（当前条目），按配置的编辑字段做 per-field 新旧值与行级 unified diff：

```json
{"data": {
  "from": {"version_id": "current", "version": null, "label": "当前", "content": {...}},
  "to":   {"version_id": "xv_...", "version": 1, "label": "v1", "content": {...}},
  "summary": {"changed_fields": ["title"]},
  "fields": [{"field": "title", "label": "标题", "from": "标题B", "to": "标题A"}],
  "unified": "…行级 +/− 文本…"
}}
```

`{version_id}` 返回单条快照全文（含 `content`）。`{version_id}` 必须属于该 experience，否则 404 `VERSION_NOT_FOUND`。

### POST /api/experience/{id}/restore

恢复到历史版本：把指定快照的字段写回当前条目，并追加一条 `source=restore` 版本（不会改写旧版本）。`{"version_id": "xv_..."}`。返回写入后的条目；跨条目或不存在返回 404 `VERSION_NOT_FOUND`。

### POST /api/runs/{id}/ablation

RAG 消融：对同一 run 的每个候选，分别用「仅候选 guidance」和「guidance + 检索到的经验教训」影子重跑，
不持久化验证状态，返回通过率对比。

```json
{"data": {
  "run_id": "run_xxx", "project_id": "m4-demo",
  "candidates": [{
    "candidate_id": "cand_xxx", "title": "...", "category": "prompt",
    "related_experience": 2,
    "without_experience": {"status": "verified", "ok": true, "before_avg": 0.0, "after_avg": 0.0, "delta": 0.0},
    "with_experience":    {"status": "verified", "ok": true, "before_avg": 0.0, "after_avg": 1.0, "delta": 1.0}
  }],
  "summary": {
    "with_experience":    {"candidates": 1, "verified": 1, "rate": 1.0},
    "without_experience": {"candidates": 1, "verified": 1, "rate": 1.0},
    "verified_rate_delta": 0.0
  }
}}
```

---

## 7. 项目清单 project.yaml

```yaml
id: lowcode-agent
name: 低代码平台 Agent
root: /mnt/d/frontend/低代码平台/apps/agent

targets:
  local_http:
    type: http_openai
    base_url: http://127.0.0.1:3000/v1
    model: deepseek-chat
    api_key_env: DEEPSEEK_API_KEY
  managed:
    type: process_http
    command: ["pnpm", "run", "start:dev"]
    cwd: .
    health_path: /health
    port: 3000
    startup_timeout_s: 60
    env_allowlist: ["NODE_ENV", "DEEPSEEK_API_KEY"]

  # 自定义 HTTP 路由（非 OpenAI 协议）：声明请求怎么拼、响应从哪取
  custom_http:
    type: http_json
    base_url: http://127.0.0.1:3002/api/v1
    path: /agent/chat
    method: POST
    headers:
      Authorization: "Bearer ${AGENT_TOKEN}"   # ${ENV} 从环境变量展开
    request:                                    # 支持 ${prompt} ${task_id} ${messages} ${session_id} ${task.<字段>}
      sessionId: "${session_id}"
      scenario: "${task.scenario}"              # 任务未提供时为空串，由目标自行兜底
      message: "${prompt}"
    response:                                   # $.a.b[0].c 或 JSON Pointer /a/b/0/c
      answer: "$.data.answer"
      session_id: "$.data.sessionId"
      tool_calls: "$.data.tool_calls"
      usage: "$.data.usage"
    stream: {format: sse}                       # 可选；不写则按普通 JSON 响应
    session: none                               # none | reuse（复用捕获到的 session id）

  # 托管启动 + 自定义路由：process_http 上加 protocol/base_path 与同样的映射
  managed_custom:
    type: process_http
    command: ["pnpm", "run", "dev:agent"]
    port: 3002
    health_path: /api/v1/agent/healthz
    protocol: http_json
    base_path: /api/v1
    path: /agent/chat
    request: {scenario: "${task.scenario}", message: "${prompt}"}
    stream: {format: sse}

surfaces:
  skills: ["skills/*.skill.md"]
  prompts: ["src/**/*.prompt.ts"]
  config: ["agent.config.json"]

safety:
  deny_paths: [".git", ".env", "node_modules"]
```

---

## 8. 数据库（SQLite）

```sql
CREATE TABLE project (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, root TEXT NOT NULL,
  manifest_json TEXT NOT NULL, created_at TEXT NOT NULL
);

CREATE TABLE target (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL,
  type TEXT NOT NULL, lifecycle TEXT NOT NULL,
  config_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'stopped'
);

CREATE TABLE taskset (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
  name TEXT NOT NULL, path TEXT, task_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE task (
  id TEXT NOT NULL, taskset_id TEXT NOT NULL,
  payload_json TEXT NOT NULL, requires_json TEXT NOT NULL DEFAULT '[]',
  PRIMARY KEY (taskset_id, id)
);

CREATE TABLE run (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL, taskset_id TEXT NOT NULL,
  target_id TEXT NOT NULL, status TEXT NOT NULL,
  budget_json TEXT NOT NULL DEFAULT '{}',
  started_at TEXT, ended_at TEXT
);

CREATE TABLE task_result (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL, task_id TEXT NOT NULL,
  status TEXT NOT NULL, answer TEXT, latency_ms INTEGER,
  usage_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE check (
  id TEXT PRIMARY KEY, task_result_id TEXT NOT NULL,
  name TEXT NOT NULL, dimension TEXT NOT NULL, weight REAL NOT NULL DEFAULT 1.0,
  passed INTEGER NOT NULL, skipped INTEGER NOT NULL DEFAULT 0,
  skip_reason TEXT NOT NULL DEFAULT '',
  expected TEXT, actual TEXT, evidence TEXT
);

CREATE TABLE candidate (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
  fingerprint TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL, category TEXT NOT NULL,
  status TEXT NOT NULL, payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE artifact (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
  kind TEXT NOT NULL, path TEXT NOT NULL, sha256 TEXT NOT NULL
);

CREATE TABLE event (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL, seq INTEGER NOT NULL,
  type TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL,
  UNIQUE (run_id, seq)
);

CREATE TABLE experience (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
  category TEXT NOT NULL, title TEXT NOT NULL, lesson TEXT NOT NULL,
  evidence_json TEXT NOT NULL DEFAULT '[]',
  scope TEXT NOT NULL DEFAULT 'project', kind TEXT NOT NULL DEFAULT 'lesson',
  status TEXT NOT NULL DEFAULT 'active', tags_json TEXT NOT NULL DEFAULT '[]',
  confidence REAL NOT NULL DEFAULT 0.6,
  source_run_id TEXT, source_candidate_id TEXT, source_change_id TEXT,
  applicability TEXT NOT NULL DEFAULT '',
  usage_count INTEGER NOT NULL DEFAULT 0, success_count INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT,
  UNIQUE (project_id, fingerprint)
);

CREATE TABLE experience_version (
  id TEXT PRIMARY KEY,
  experience_id INTEGER NOT NULL,
  version INTEGER NOT NULL,
  content_json TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'update',
  created_at TEXT NOT NULL,
  UNIQUE (experience_id, version)
);
```

---

## 9. MCP Server（M4，已实现）

传输：stdio（JSON-RPC 2.0，逐行）。启动：

```bash
evolva mcp-server [--db PATH] [--home PATH]
```

客户端配置示例（Claude Desktop / Claude Code）：

```json
{"mcpServers": {"ease": {"command": "evolva", "args": ["mcp-server"]}}}
```

> MCP 上报的 server name 为 `ease`；旧的 `agentclinic` 控制台脚本仍可启动同一个 server（deprecated alias）。

工具列表：

| 工具 | 入参 | 出参 |
|---|---|---|
| `list_projects` | — | 项目数组（id/name/root/targets） |
| `list_tasksets` | `project_id` | 该项目用过的任务集路径数组 |
| `run_eval` | `project_id, target, taskset, wait=true, timeout_s=120` | run 对象 |
| `get_report` | `run_id` | 报告 JSON |
| `propose_candidate` | `run_id, refresh=false` | 候选数组（含 `writes_back=false`） |
| `verify_candidate` | `candidate_id, max_tasks=3` | 影子验证结果 |

工具调用结果为 MCP `content: [{type: "text", text: <JSON>}]`；参数错误返回 `isError`/JSON-RPC 错误。
不提供写回工具：写回与导出仍需在 Web UI 或 HTTP API 中显式触发；MCP 侧始终保持只读。
