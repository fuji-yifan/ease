# EASE · 评测驱动的智能体自进化

> Evaluation-driven Agent Self-Evolution：给本地 Agent 做一次确定性评测，拿到可解释的证据与可验证的改进建议——**默认只读；验证通过的候选可显式写回，并保留快照随时回退**。

EASE 是一个面向本地 Agent 项目的评测与自进化建议系统。它的 agent 引擎内核移植自 [Evolva](https://github.com/koppx/Evolva)（Apache-2.0），在其之上自研目标连接层、白盒扫描层和 Web 产品层：

- 连接任意本地 Agent：**已在运行的服务**，或**由 EASE 托管启动的进程**
- 用统一任务集跑确定性评测，输出可解释的分数与证据
- 从失败轨迹中挖掘改进候选（prompt / 技能文档 / 配置）
- 用**影子重跑**验证候选是否真的有效
- 产出 unified diff 与建议说明；**默认不写回**，只有影子验证通过的候选才能人工确认后写回，并保留 EASE 快照可回退（不提交、不开 PR）

---

## 为什么叫 EASE

| 环节 | 系统行为 |
|---|---|
| 接入 | 连接目标：external / managed 两种接入方式 |
| 评测 | 确定性断言 + 轨迹断言 + LLM judge |
| 证据 | 失败聚类、根因定位、引用证据链 |
| 建议 | 结构化增量 + diff，标明影响面与风险 |
| 验证 | 影子重跑，用同一任务集验证建议的实际收益 |
| 沉淀 | 经验库 RAG，后续建议检索历史经验 |

---

## 核心闭环

```
连接目标 → 扫描项目 → 准备任务集 → 评测 → 打分/门禁
      → 证据挖掘 → 生成候选 → 影子重跑验证 → 导出 diff
```

## 两种接入方式

| | 已运行服务（external） | 托管启动（managed） |
|---|---|---|
| 前提 | 用户已启动 Agent，暴露 OpenAI 兼容接口 | 用户提供启动命令，EASE 拉起进程 |
| 生命周期 | 由用户管理 | 端口轮询就绪 → 评测 → 进程组回收 |
| 对上层 | 完全一致（同一个 `TargetAdapter`） | 完全一致 |

目标协议也不只 OpenAI 兼容一种：`http_json` 可在 manifest 里声明请求模板与响应取值路径，支持普通 JSON 与 SSE 流式，自定义接口（如 `POST /api/v1/agent/chat`）无需改代码即可接入；`mcp` 直接把一个 stdio MCP server 当评测对象——评测提示词作为目标工具的首个 string 参数传入，答案取工具返回的文本内容，跨任务复用同一进程。

## 技术栈

- **引擎**：Python 3.12 · FastAPI · Pydantic v2 · SQLite
- **模型接入**：OpenAI SDK / LiteLLM
- **RAG**：sentence-transformers（bge-small-zh）· sqlite-vec
- **协议**：HTTP / OpenAI 兼容 · 自定义 JSON / SSE（`http_json`）· MCP（stdio / streamable HTTP）
- **前端**：Vue 3 · Vite · Vuestic UI · Pinia
- **目标示例**：LangGraph.js · NestJS · Prisma/MySQL

## 目录

```
evolva/                 # agent 内核（移植自 Evolva）+ 自研 connectors/project/web 层
  connectors/           # 目标连接层：native / http_openai / http_json / process_http / mcp
  project/              # 白盒层：discover / manifest / scanner / diff / safety
  web/                  # Web 服务：store / worker / FastAPI / SSE
frontend/               # Vue3 前端（项目 / 任务集 / 评测 / 建议）
docs/                   # 产品、开发、API 文档
```

## 快速开始（M4 形态）

> 命令统一使用 `evolva`；旧的 `agentclinic` 控制台脚本保留为兼容别名，行为一致。

```bash
# 0. 安装（Python 侧）
python -m pip install -e ".[dev,web]"

# 一键启动
#   Windows cmd / 资源管理器双击：start.bat
#   WSL / Git Bash：./start.sh
# 可选：SKIP_FRONTEND=1 ./start.sh 只起后端；API_PORT=8790 改端口

# 手动启动方式：
# 1. 启动 EASE API
evolva serve --host 127.0.0.1 --port 8787

# 2. 启动前端（另开终端）
cd frontend && npm install && npm run dev
# 浏览器打开 http://127.0.0.1:5173

# 3. 给一个项目根目录，自动识别启动方式并生成 manifest（写到 ~/.ease，不动源码）
evolva init --project ./my-agent
# 已有 project.yaml 时也可跳过这步

# 4. 没有任务集时，让 EASE 为项目生成一份（默认离线规则生成）
evolva taskset generate --project ./my-agent --mode rules
# 产物：~/.ease/projects/my-agent/tasksets/generated.jsonl
# --dry-run 只看内容；--mode auto 在配置了 OPENAI_API_KEY 时追加 LLM 任务

# 也可以纯 CLI 跑一次评测（报告与建议写到 ~/.ease/）
evolva run --project ~/.ease/projects/my-agent/project.yaml \
           --taskset ~/.ease/projects/my-agent/tasksets/generated.jsonl \
           --target managed

# 报表与建议输出在 ~/.ease/projects/<id>/reports/
#   <run>.json             评测报告
#   <run>.suggestions.json 建议候选（含 unified diff；默认不写回）

# 可选：把已声明的 surface 切成确定性章节锚点（file:line 区间，建议页可直接定位章节）
# evolva project scan --project ~/.ease/projects/my-agent/project.yaml --max-anchors 100 --json

# 5. 作为 MCP stdio Server 挂到任意 MCP 客户端
evolva mcp-server
```

> 首次启动时，如果 `~/.ease` 不存在而 `~/.agentclinic` 存在，EASE 会**复制**旧目录内容并生成 `ease.db` 快照，旧目录只读保留、绝不删除。也可用 `EASE_HOME` 指定目录（旧变量 `AGENTCLINIC_HOME` 仍可识别）。

前端「接入新项目」也支持直接填项目根目录（Windows 路径如 `D:\frontend\my-agent` 会自动转成 WSL 路径）：先「检测」预览自动生成的 manifest 与提示，再「确认接入」。

前端页面：项目列表 → 连接配置（target / surfaces）→ 任务集管理 → 评测运行（SSE 实时事件）→ 建议中心 → 变更记录 → 经验库。任务集**按项目归档**，存放在 `<ease_home>/projects/<project_id>/tasksets/`，任务集页可按项目选择、预览、重命名、删除或同名覆盖保存；「生成任务集」支持规则生成（离线）与可选的 LLM 增强，生成后先预览/编辑再保存。项目页的任务集下拉默认选中上次使用的任务集，并可直接开始评测。建议中心支持接受/忽略、影子验证、导出 outbox、受控写回与 RAG 有/无经验库消融；只有 `verified` 候选显示「写回源码」，写回前展示文件与行级 diff，写回后自动重跑受影响任务并记录分数。

候选生命周期：`proposed → accepted/dismissed`，影子重跑改写为 `verified/rejected`，写回时进入 `applying → applied`，导出后为 `exported`。影子验证与导出只会写 `<ease_home>/projects/<id>/outbox/` 和 SQLite。写回仅限 manifest `surfaces` 声明**且为 Markdown / 纯文本**（`.md/.markdown/.mdx/.txt/.prompt`）的文件：先落 EASE 快照（`<ease_home>/projects/<id>/changes/<change_id>/`），再以原子写替换，可在「变更记录」页按快照精确回退。声明在 `surfaces` 里的 `.ts/.py` 等代码文件只参与扫描，不会收到写回。

写回后的评测：托管目标（`process_http`）自动重跑受影响任务；外部目标（`http_openai/http_json`）不会自动重启，评测标记为「待重载」，需人工重新构建/重启后，在变更记录页点「重新评测」。任务集若沿用旧场景名，可在 manifest 用 `scenario_aliases` 映射到目标实际认识的场景。

MCP Server 暴露 `list_projects / list_tasksets / generate_taskset / run_eval / get_report / propose_candidate / verify_candidate` 七个工具，不提供写回工具。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/PRODUCT.md](docs/PRODUCT.md) | 产品定位、用户、闭环、页面、指标、演示剧本 |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | 架构、核心抽象、精确 patch 清单、里程碑、测试策略 |
| [docs/API.md](docs/API.md) | HTTP API、SSE、报告与候选契约、任务集格式、数据表 |
| [docs/UPSTREAM_README.md](docs/UPSTREAM_README.md) | 内核来源项目 Evolva 的原始说明（归档） |

## 与 Evolva 的关系

- agent 内核（执行引擎、记忆、技能、RAG、Loop、workflow、工具层）自 [Evolva](https://github.com/koppx/Evolva)（Apache-2.0）原样移植，其版权声明按协议保留于 LICENSE。
- 评测层在内核上做了两处适配：评测入口注入 `TargetAdapter`（Evolva 原生 Agent 退化为 `EvolvaTargetAdapter`，用于回归自测）；能力缺失的检查项按 `skipped` 处理，不计入得分分母（上游原判失败）。
- 目标连接层（connectors）、白盒层（project）与 Web 产品层（web + frontend）全部自研。
- EASE 是独立项目，不跟随 Evolva 上游演进；内部 Python 包名沿用 `evolva` 仅因内核文件的 import 路径依赖它，对外产品名为 **EASE**，CLI 主入口为 `evolva`。

## 许可

Apache-2.0。内核来源项目 Evolva 同为 Apache-2.0，其版权与许可声明按协议保留。
