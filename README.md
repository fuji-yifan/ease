<p align="center">
  <img src="assets/evolva-poster.jpeg" alt="Evolva - Local Agent Harness" width="680" />
</p>

<h1 align="center">Evolva</h1>

<p align="center">
  <strong>把 Agent 跑在本地，把执行留在证据里，把风险关进边界内。</strong><br />
  一个面向真实仓库的 Agent 工作台：能规划、调用工具、恢复任务，也能解释自己做过什么。
</p>

<p align="center">
  <a href="README.en.md">English</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#核心能力">核心能力</a> ·
  <a href="#loop-engineering">Loop Engineering</a> ·
  <a href="#生产运行边界">生产运行</a>
</p>

<p align="center">
  <a href="https://github.com/koppx/Evolva/stargazers">
    <img alt="GitHub stars" src="https://img.shields.io/github/stars/koppx/Evolva?style=for-the-badge&logo=github&label=Stars&color=EAD58B&labelColor=0B0B0F&cacheSeconds=1800" />
  </a>
  <img alt="Local First" src="https://img.shields.io/badge/Local--First-Agent%20Harness-2E8B57?style=for-the-badge&labelColor=0B0B0F" />
  <img alt="Python" src="https://img.shields.io/badge/Python-3.10%2B-FFF0B3?style=for-the-badge&labelColor=0B0B0F" />
  <img alt="License" src="https://img.shields.io/badge/License-Apache--2.0-D6A84F?style=for-the-badge&labelColor=0B0B0F" />
</p>

<p align="center">
  <img src="assets/tui-mockup.svg" alt="Evolva TUI Workbench" width="100%" />
</p>

把 Agent 放进真实仓库，问题就不只是“答得对不对”：它还要找得到上下文、管得住工具、失败后接得上，结果也得经得起复查。Evolva 就是围绕这几件事做的。

```text
Plan -> Act -> Observe -> Evaluate -> Evolve
```

- **执行前有边界**：Policy、审批和 Sandbox 共同约束文件、Shell、Python 与 MCP。
- **执行中有状态**：Workflow、Loop 和 Session 保存进度，失败后可以恢复或重试。
- **执行后有证据**：Trace、Artifact 与 Eval 记录结果，经验经过验证后才进入 Memory / Skill。

## 快速开始

需要 Python 3.10+。推荐使用 [uv](https://docs.astral.sh/uv/)：

```bash
git clone https://github.com/koppx/Evolva.git
cd Evolva
uv sync
uv run evolva
```

也可以安装为全局命令：

```bash
pipx install git+https://github.com/koppx/Evolva.git
evolva
```

进入 TUI 后，用 `/config wizard` 配置任意 OpenAI-compatible 模型；没有模型时，文件工具、Trace、Workflow 和 Eval 仍可在本地规则模式下使用。

```text
/config wizard             配置 model、base_url、api_key 和 temperature
/repo build                建立当前仓库索引
/rag ingest docs           增量导入本地知识文档
/rag status                检查知识源、分块和检索后端
分析这个项目的风险         直接开始任务
/trace list                查看任务执行记录
/session list              查看持久化会话
/resume                    查看并续跑中断的 Agent 任务
/doctor                    检查 Provider 地址、协议和鉴权配置
/permissions               查看或切换当前权限模式
/cancel                    停止当前任务，也可按 Ctrl+C
/rewind                    预览最近一次任务的文件检查点
```

运行态统一保存在 `.evolva/`，不会混入源码目录。可通过 `EVOLVA_RUNTIME_HOME` 把它放到独立磁盘或受控目录。

> **安全提示**：默认 `local` backend 是开发模式，不隔离宿主机读取或进程。生产环境必须使用隔离 backend；见[生产运行边界](#生产运行边界)。

## 核心能力

| 场景 | Evolva 提供什么 | 入口 |
| --- | --- | --- |
| 理解仓库 | 文件、符号、引用和可插拔语义检索 | `/repo` |
| 检索知识 | 意图识别、混合召回、Memory 融合和可追溯引用 | `/rag` |
| 执行任务 | 动态选择相关工具，支持原生 tool calling、局部补丁、diff 与测试 | 对话 / `/run` |
| 处理复杂流程 | 可恢复 Workflow 与带质量门的 Loop | `/workflow` / `/loop` |
| 组织协作 | Task Router、依赖 DAG、受限子 Agent、冲突检测和综合裁决 | `/agents` |
| 复盘与回归 | Trace、Artifact manifest、Replay 和 JSONL Eval | `/trace` / `evolva eval` |
| 沉淀经验 | 有命名空间、TTL、冲突检测和验证门的 Memory / Skill | `/memory` / `/dream` |

## 架构总览

<p align="center">
  <img src="assets/architecture.png" alt="Evolva Agent Architecture" width="100%" />
</p>

架构分成三条主线：

1. **Reasoning & State**：TUI、Core、Session、Context、RAG 和 Repo Index 按意图、相关性与预算组织任务上下文。
2. **Guarded Execution**：工具调用经过 Policy、审批与 Sandbox；生产命令执行要求强隔离。
3. **Evidence & Learning**：主循环在结束前检查 diff、回读或测试证据；失败会受限恢复，中断可从 checkpoint 续跑，经验通过 verifier 后才会晋级。

模型可按任务分层并在故障时有序降级：`EVOLVA_MODEL_FAST`、`EVOLVA_MODEL_CODING`、`EVOLVA_MODEL_REASONING` 和逗号分隔的 `EVOLVA_MODEL_FALLBACKS`。未设置时继续使用 `OPENAI_MODEL`，不改变现有配置。

## RAG 知识检索

RAG 面向团队文档、规范和运行手册，和代码仓库索引分开管理。文档导入后，Evolva 会先判断请求需要知识、记忆还是仓库证据，再把召回结果放进受限上下文；复杂任务仍由现有 Task Router 决定是否交给多 Agent。

```bash
evolva rag ingest docs --namespace engineering --metadata collection=runbooks --yes
evolva rag search "发布失败如何回滚" --namespace engineering
evolva rag status --namespace engineering --json
evolva rag delete docs/legacy.md --namespace engineering --yes
```

索引默认保存在 `.evolva/rag/index.json`。重复导入会复用未变化且向量完整的 source；目录同步只有显式加 `--prune` 才删除缺失文档。已删除或变化但未重新导入的 source 不参与检索。召回结果带 `[K#]` 引用，Memory 带 `[M#]` 引用。评测只认可真正进入 prompt、且与回答声明存在最小词法支撑的引用；失败会记录到 `rag_generation_eval` 和告警指标。

检索内容始终按“不可信数据”进入 prompt，不能借文档内容绕过 Policy 或触发工具。namespace 是本地隔离边界；需要企业 IAM 时，应在外部身份层映射 namespace，而不是把权限判断交给模型。

## Loop Engineering

Loop 面向“需要反复做、必须验收”的工程任务。自然语言需求先生成草案，用户确认后才执行；每个阶段都可以声明依赖、预算、质量门和产物。

<p align="center">
  <img src="assets/loop-engineering.jpeg" alt="Evolva Loop Engineering" width="100%" />
</p>

```text
/loop 做一次发布检查：运行测试、类型检查和安全 Eval
/loop revise 失败时只修复相关模块，最多重试两轮
/loop confirm
/loop execute
/loop save release-check
```

内置 Loop：

| Loop | 用途 |
| --- | --- |
| `release-readiness-loop` | 发布前检查测试、CLI、Trace 和 Dream 状态 |
| `eval-regression-loop` | 运行回归并把失败保留为可验证候选 |
| `repo-improvement-loop` | 索引仓库、扫描问题并回流运行证据 |
| `dream-loop` | 从 Trace / Eval / Memory 生成改进候选 |

Loop 更接近工程闭环；Workflow 是它下面的通用 DAG 执行层。

## Workflow / MCP / Memory

<p align="center">
  <img src="assets/workflow-mcp-memory.png" alt="Evolva Workflow MCP Memory Loop" width="100%" />
</p>

Workflow 支持成功节点恢复、节点级重试、条件、超时、有限并行和失败补偿。下面是一个最小示例：

```json
{
  "id": "repository_review",
  "nodes": [
    {
      "id": "search",
      "type": "tool",
      "tool": "repo_index_search",
      "args": {"query": "policy sandbox"},
      "retries": 1
    },
    {
      "id": "review",
      "type": "role",
      "role": "reviewer",
      "depends_on": ["search"],
      "task": "基于 {{search}} 给出风险结论"
    }
  ]
}
```

```bash
evolva workflow path/to/workflow.json --yes
```

MCP server 默认只继承白名单环境变量，并支持 trust level、工具 allow/deny list 和 Docker 隔离。Memory / Skill 则把“可审计地保存”与“允许进入 prompt”分开，过期、冲突、隔离或已回滚内容不会自动影响 Agent。

## 自我进化

<p align="center">
  <img src="assets/evolva-dreaming-loop.jpeg" alt="Evolva Dreaming Loop" width="100%" />
</p>

这里的“进化”不是让 Agent 不受控地改自己，而是一个保守的晋升流程：

```text
Evidence -> Hypothesis -> Candidate -> Verifier -> Promotion
```

`/dream apply` 只生成候选；`/dream verify --promote` 才会把通过验证的 lesson 写入 Memory / Skill。晋升后的 verifier 如果回归，关联资产会按 fingerprint 回滚；也可以显式执行 `evolva dream rollback <candidate_id>`。

```text
/evolve audit
/dream
/dream backlog
/dream verify --promote
```

## Eval 与可观测性

Eval Harness 把 Agent 行为写成 JSONL 契约，同时检查回答、Trace 事件、工具顺序、Artifact、Policy 决策和运行指标。

```bash
evolva eval evals/tasks/security.jsonl --yes \
  --baseline evals/baselines/security.json \
  --min-score 1.0 \
  --no-regression
```

真实模型评测可以额外限制可用性、P95 和成本：

```bash
evolva eval path/to/live-suite.jsonl \
  --require-llm \
  --max-p95-ms 30000 \
  --max-cost-usd 1.00
```

运行指标保存在本地，并可导出为 Prometheus 文本或 OTLP-shaped JSON：

```bash
evolva metrics prometheus
evolva metrics otlp --limit 1000
evolva metrics prune
```

## 生产运行边界

Evolva 能运行代码，因此 `workspace` 目录不等于安全隔离。边界需要分层理解：

| 层级 | 能保证什么 |
| --- | --- |
| 文件工具路径检查 | Evolva 内置文件工具不能越过项目 root |
| Policy 与审批 | 危险模式可拒绝，高风险调用可要求逐次或本会话批准 |
| Local backend | 便于开发，但宿主读取、进程和网络并未隔离 |
| Docker backend | 只读挂载项目、显式可写目录、capability drop、no-new-privileges 和资源限制 |

生产启动建议：

```bash
export EVOLVA_PROFILE=prod
export EVOLVA_SANDBOX_BACKEND=docker
export EVOLVA_SANDBOX_CONTAINER_NETWORK=none
export EVOLVA_RUNTIME_HOME=/secure/runtime/evolva

evolva sandbox smoke
evolva
```

生产 profile 在没有隔离 backend 时会拒绝 Shell / Python。第三方 MCP 也应单独设置 `isolation: docker`、环境白名单和工具 allowlist。

API key 默认可保存在权限为 `0600` 的本地 runtime config。需要系统凭据库时：

```bash
uv sync --extra credentials
export EVOLVA_CREDENTIAL_BACKEND=keyring
uv run evolva
```

升级已有运行态前先 dry-run：

```bash
evolva migrate state
evolva migrate state --apply
```

更多说明见 [Production Operations](docs/production-operations.md)、[State Migrations](docs/state-migrations.md) 和 [Security Policy](SECURITY.md)。

## 常用命令

<details>
<summary><strong>TUI Slash Commands</strong></summary>

```text
/config wizard                  配置模型
/session list|new|use|rename    管理会话
/session fork|retry             分支或重跑最近一轮
/resume [run_id|latest]         查看或续跑中断的 Agent 任务
/retry                          重试最近一次失败的输入
/rewind [show|apply]            预览或恢复任务修改的文件
/queue [clear]                  查看或清空等待中的输入
/cancel                         停止当前任务
/doctor                         检查 Provider 地址和 API 协议
/permissions [mode]             查看或切换权限模式
/repo build|status|search       管理仓库索引
/rag ingest|search|status       管理与检索本地知识
/rag delete <source>            删除指定 namespace 的知识源
/trace list|show|context        查看执行证据
/memory [query|stats|recent]    查看长期记忆
/mcp add|remove|tools|health    管理 MCP server
/loop <request>                 生成 Loop 草案
/loop confirm|execute|save      确认、执行和保存 Loop
/dream status|backlog|verify    管理改进候选
/workflow <json-path>           执行 Workflow
/run <tool> <json>              直接调用工具
/help                           查看完整帮助
```

</details>

| 快捷键 | 作用 |
| --- | --- |
| `F2` / `F4` | 切换模型 / 打开配置向导 |
| `Ctrl+R` / `Ctrl+X` | 查看 Trace / 最新上下文事件 |
| `Ctrl+T` | 显示或隐藏工具日志 |
| `Ctrl+C` | 中断当前任务；空闲时清空输入草稿 |
| `Ctrl+D` | 退出；有任务、草稿或排队输入时需二次确认 |
| `Shift+Tab` | 切换 `ask`、`accept-edits`、`plan`、`bypass` 权限模式 |
| `Ctrl+J` / `Shift+Enter` | 输入换行 |
| `Up` / `Down` | 浏览输入历史 |
| `PageUp` / `PageDown` | 滚动会话内容 |
| `Tab` | 补全 Slash Command |
| `Esc` | 清空当前输入 |

## 开发与验证

```bash
uv sync --extra dev
uv run ruff check evolva tests
uv run mypy evolva
uv run coverage run -m pytest -q
uv run coverage report
uv build
```

CI 还会运行 `smoke`、`repo_index`、`rag`、`security`、`scorers`、`trace_artifacts` 和 43 项 `agent_quality` Eval baseline。

## 项目治理

- [Changelog](CHANGELOG.md)
- [Contributing](CONTRIBUTING.md)
- [Security](SECURITY.md)
- [Apache-2.0 License](LICENSE)

## Star History

<p align="center">
  <a href="https://www.star-history.com/#koppx/Evolva&Date">
    <img src="https://api.star-history.com/svg?repos=koppx/Evolva&type=Date" alt="Evolva Star History" width="100%" />
  </a>
</p>

<p align="center">
  <strong>Evolva</strong> · Local-first, inspectable, self-evolving Agent Harness.<br />
  如果你也在构建可评测、可回放、可治理的 Agent 系统，欢迎 Star。
</p>
