# EASE 评测深度与自进化落地方案

> 版本：v1.4（2026-12-02 实施状态收口：P0–P3 必做项全部完成，可选项按用户决定暂不实施；状态见 §1.5）
> 日期：2026-12-02（P0 实施 2026-11-29，P1 实施 2026-11-30，P2 实施 2026-12-01，P3-A4b 实施 2026-12-02）
> 适用仓库：`/mnt/d/frontend/agentclinic`
> 前置状态：M0–M4、P0 治理、P1 任务集快照、LLM 任务集能力覆盖已完成
> 范围：通用 Agent 项目（native / http_openai / http_json / process_http / MCP），不针对某个具体业务 agent 扩展协议字段

---

## 1. 背景与目标

### 1.1 问题

EASE 目前可以「接项目、跑评测、出候选、影子验证、写回、复评、回滚」，但面向任一 Agent 项目时，还有两处不成立：

1. **评测不够深**：外部目标（http_json / http_openai / process_http）的轨迹类断言不可用，任务质量缺少生成后的守卫，同一任务只跑一次。
2. **自进化不够实**：候选 guidance 直接复制测试字面量（教考试），影子验证只跑少量受影响任务且允许「零提升」通过，经验库没有进入候选生成回路。

### 1.2 目标

- 对任意 Agent 项目，只要目标能暴露回答或工具调用中的任意一种，就能断言**行为**而不只是文本。
- 任务集生成后自动做质量守卫，坏任务不静默进入评测。
- 进化候选默认写**抽象规则**，不写测试字面量；用「受影响 + 回归 + 留出」三集验证，拒绝过拟合。
- 经验库从「事后消融」升级为「候选生成的先验」，并保留消融作为评估手段。
- 所有新增能力保持向后兼容：旧任务集、旧报告、旧候选、旧经验可继续使用。

### 1.3 非目标

- 不为低代码平台的 `confirm_required` 两步回执硬编码任务字段；协议特化断言通过 A2 的项目侧 scorer 插件解决。
- 不接管目标运行、不替用户自动改源码、不做多 trial 默认开启（A4b 可选）。
- 不引入新的数据库表；新增信息全部放在既有 JSON 字段中。
- 不在本文档阶段修改生产配置或提交代码。

### 1.4 成功标准

| 编号 | 可度量标准 |
|---|---|
| G1 | 外部 http_json 目标可对 `expected_tools` / `forbidden_tools` / `expected_tool_sequence` 给出 pass/fail，能力缺失时给出 skipped 而非失败 |
| G2 | 生成 12 条 LLM 任务时，质量守卫至少能标出「无依据字面量 / 无行为断言 / 近重复 / confirmation 无禁完成声明」中的任意问题，且不误伤正常任务 |
| G3 | 构造「受影响任务提升、留出任务下降」的候选时，影子验证判为 rejected，不能进入写回 |
| G4 | 候选 guidance 中不再出现长度 ≥12 字符的测试字面量（除非项目显式开启字面量模式）；字面量命中写入 evidence 与 overfit_risk |
| G5 | 同类失败复现时，候选能看到并使用历史已验证经验，usage/success 计数正确增长 |

### 1.5 实施状态（2026-12-02）

**结论：必做项全部完成；可选项按用户决定暂不实施。**

| 条目 | 状态 | 实施位置 / 备注 |
|---|---|---|
| A1 轨迹指标与工具断言通用化（P0） | ✅ 已实施 | `eval/harness.py`、`eval/scorers.py`、`connectors/http_json.py`、`connectors/http_openai.py`、`project/taskset_gen.py`；`tests/test_eval_tools.py` |
| A2 项目侧 scorer 插件（P2） | ✅ 已实施 | `eval/scorer_plugins.py`、`manifest.py`、`worker.py`、`verifier.py`、`cli.py`；`tests/test_plugin_scorers.py` |
| A3 任务质量守卫（P1） | ✅ 已实施 | `project/taskset_gen.py`（`validate_tasks`）、`TasksetView.vue` |
| A4a capability catalog 兜底（P2） | ✅ 已实施 | `project/taskset_gen.py`、`manifest.py`（`capabilities`）、`TasksetView.vue` |
| A4b trials（P3） | ✅ 已实施（默认关闭） | `RunIn.trials` 1..3、`store` 列、`worker`、`harness.combine_trial_results`、RunView；`tests/test_trials.py`。默认 `trials=1` |
| B1 候选去字面化·最小版（P0） | ✅ 已实施 | `project/advisor.py`（抽象模板、literal_leak、overfit_risk、guidance_style） |
| B1 可选 LLM 抽象化（P2） | ⏸ 暂不实施 | 用户 2026-12-02 决定；配置项 `advisor.llm_synthesis` 未实现 |
| B2 三集验证与严格门槛（P0） | ✅ 已实施 | `project/splits.py`、`project/verifier.py`、`web/service.py`、`web/app.py`；`tests/test_verification.py` |
| B3 经验进入候选生成回路（P1） | ✅ 已实施 | `advisor.py`（检索/注入）、`service.py`、`store.py`（usage/stale）、`tests/test_suggestions.py` |
| B4 写回复评与降级提示（P1） | ✅ 已实施 | `change_worker.py`、`verifier.py`、`ChangesView.vue`；`tests/test_change_eval.py` |
| P3 定期复评与自动降级巡检 | ⏸ 暂不实施 | 用户 2026-12-02 决定 |
| P3 留出集轮换策略与污染提示 | ⏸ 暂不实施 | 用户 2026-12-02 决定 |

**验证记录**：全量 `pytest` **602 passed / 1 skipped**、`vitest` 13 passed、`vue-tsc + vite build` 通过；真机闭环（shadow 验证 → apply → 目标重启 → 复评 degraded → rollback → 重启）已实测。代码提交 `00b4f9b`（P0–P3 代码/前端/测试），文档提交 `74c3b32`（API/DEVELOPMENT/README 等）。

---

## 2. 现状审计

### 2.1 评测与进化数据流

```
run worker
  load_tasks(taskset.jsonl) ──> EvalHarness.run_task(task)
        │                          ├─ native: agent.chat() / probe
        │                          ├─ external: target.run() per turn
        │                          └─ score_report(task, answer, tool_logs, trace, metrics)
        │                                    └─ ScorerRegistry（内置 scorer）
        ▼
  report_payload: tasks[id].{passed,score,checks,metrics,...}
        │
        ├─ write_suggestions → advisor.build_suggestions → candidates(guidance/diff)
        ├─ store.upsert_candidates
        └─ gate（可选）
```

验证链路：

```
verify_candidate → select_affected_tasks(≤3/≤5) → _run_evaluation(PromptOverlayTarget)
  before = report 分数；after = 带 overlay 重跑
  ok = 无回归 且 (提升 或 持平)
```

### 2.2 缺口清单

#### 评测深度

| 编号 | 缺口 | 证据位置 | 现状行为 |
|---|---|---|---|
| E1 | 外部目标的调用工具指标缺失 | `evolva/eval/harness.py:133-158` | `metrics` 只填 `tool_call_count`，`selected_tools` 恒为 `[]` |
| E2 | 工具序列断言只认 native 日志格式 | `evolva/eval/scorers.py:734-744` | 正则 `TOOL\s+([\w_.-]+)`；http_json 日志是 `name: summary`（`evolva/connectors/http_json.py:196-200`） |
| E3 | 生成端禁用轨迹字段 | `evolva/project/taskset_gen.py:78-85` | `expected_tool_sequence` / `expected_selected_tools` / `forbidden_selected_tools` 在 `NATIVE_ONLY_KEYS` 中被丢弃 |
| E4 | 任务质量无生成后守卫 | `evolva/project/taskset_gen.py:248-344` | `sanitize_task` 只做字段清洗；scenario 合法性、断言依据、重复、轴语义均不检查 |
| E5 | 单 trial，无稳定性 | `evolva/eval/harness.py:702-734` | 每任务一次运行；summary 只有 pass_rate/avg_score |
| E6 | 外部目标 prompt 预算无意义 | `evolva/eval/scorers.py:274-277`、`harness.py:133` | `prompt_chars` 恒为 0，`max_prompt_chars` 永远通过 |
| E7 | 协议特化断言无通用出口 | `evolva/eval/scorers.py:144-190` | 只能平台内置 scorer；项目无法注册自己的断言 |

#### 自进化

| 编号 | 缺口 | 证据位置 | 现状行为 |
|---|---|---|---|
| S1 | 候选 guidance 教考试 | `evolva/project/advisor.py:202/253/294` | 「回复必须显式包含 `X`」「不得输出 `X`」「必须执行/命中 `X`」直接复制测试字面量 |
| S2 | 验证面窄且门槛弱 | `evolva/project/verifier.py:81-118/162-180/190` | 只选 evidence 或失败任务，≤3/≤5 条；`delta=0` 也算 verified；无留出集 |
| S3 | 经验库不进候选生成 | `evolva/web/service.py:391-439`、`evolva/project/advisor.py:106-145` | 经验只用于 `experience_ablation` 与 `merge_history` 展示；`build_suggestions` 不接收经验 |
| S4 | 写回复评无降级提示 | `evolva/project/verifier.py:263-332`、`evolva/web/change_worker.py` | 复评 `ok=false` 只写 detail，无 degraded 标记、无一键回滚入口 |
| S5 | 经验本身可能是旧字面量 | `evolva/web/store.py:928-980` | `lesson = candidate.guidance or rationale`；旧候选的字面量 guidance 会被原样复用 |

### 2.3 根因归纳

1. **指标契约按 native 设计**：外部目标被当成「只有 answer + tool_logs 的黑盒」，Trajectory 里已有的 `tool_calls` 没有转成通用指标。
2. **生成与验证没有「泛化」概念**：任务集既用于发现问题，又用于证明修复，没有留出集；候选为通过现有测试而生。
3. **经验是旁路**：经验库只做展示与消融，候选生成阶段无先验，无法复用历史有效规则。
4. **状态机只表达 verified/rejected**：没有 weak/neutral 语义，导致「零提升」与「真提升」共用 verified。

---

## 3. 设计总则

1. **通用信号优先**：只用所有目标都可能提供的回答、工具调用、轨迹、时延；协议细节下沉到项目插件。
2. **能力缺失 = skipped，不是 failed**：目标无法暴露某类信号时，相关检查应 skipped 并带原因，避免把「测不了」误判成「做不到」。
3. **fail-closed**：插件加载失败、配置非法、验证无法执行时，明确报错，不静默放行。
4. **读写分离**：候选生成与影子验证始终只读；只有显式确认的 apply 才写项目文件。
5. **可解释**：每个 verdict 必须能落到具体任务、分组、前后分数与回归清单。
6. **成本可控**：验证默认组小（3+3+3），上限可配；trials 默认 1，由用户显式开启。
7. **向后兼容**：旧任务集、旧 report、旧 verify_json 不迁移也能展示；`candidate.status` 不新增枚举值，新语义放进 `verification.verdict`。

---

## 4. 评测深度设计

### 4.1 A1：轨迹指标通用化（P0，✅ 已实施）

#### 4.1.1 统一指标契约

在 `EvalHarness` 的 `metrics` 中新增并明确以下字段：

| 指标 | 语义 | 来源 |
|---|---|---|
| `invoked_tools: list[str]` | 本次运行实际被调用的工具名，按调用顺序、保留重复 | 外部目标：`Trajectory.tool_calls[*].name`；native：由 `tool_logs` 的 `TOOL name` 行解析 |
| `invoked_tools_available: bool` | 目标是否具备「调用工具」这一信号 | http_json：`response.tool_calls` 已配置则为 true；http_openai/native：视实现声明；否则 false |
| `selected_tools: list[str]` | 模型在调用前「选中进上下文」的工具集合（native 语义，保留） | 仅 native probe/selection 路径 |
| `selected_tools_available: bool` | 目标是否具备「调用前选择工具」信号 | native 置 true；external 置 false |
| `tool_call_count: int` | 调用次数 | 既有 |
| `prompt_chars: int` | 本轮发给目标的提示字符数 | 外部目标：连接器在 `Trajectory.raw` 记录渲染后请求体长度，harness 回填；缺失时用最后一条 user message 长度 |

**实现要点：**

- `harness.run_task` 外部分支（当前 `harness.py:138-158`）：
  ```python
  calls = [tc for tc in (last.tool_calls or []) if isinstance(tc, dict)]
  invoked = [str(tc.get("name") or "").strip() for tc in calls]
  metrics["invoked_tools"] = [name for name in invoked if name]
  metrics["invoked_tools_available"] = bool(last.raw.get("tool_calls_available"))
  metrics["prompt_chars"] = int(last.raw.get("request_chars") or len(last_prompt))
  ```
- native chat 分支（`harness.py:166-185`）从 `all_tool_logs` 解析 `TOOL name` 填充 `invoked_tools`，`invoked_tools_available=True`。
- `http_json` 连接器在 `run()` 返回前写入：
  ```python
  raw["tool_calls_available"] = "tool_calls" in self.response_spec
  raw["request_chars"] = len(body_text)
  ```
  SSE/NDJSON 与 JSON 路径一致；`http_openai` 不声明工具调用能力。

#### 4.1.2 任务字段与 scorer

**新增通用任务字段：**

```jsonc
{
  "expected_tools": ["form_search"],
  "forbidden_tools": ["form_delete"],
  "expected_tool_sequence": ["form_search", "form_get"]
}
```

- `expected_tools` / `forbidden_tools`：按集合判定，重复调用不影响。
- `expected_tool_sequence`：按子序列判定，使用顺序化 `invoked_tools`。

**新增 scorer `tools_used`：**

```python
def tools_used_scorer(task, context):
    if not context.metrics.get("invoked_tools_available"):
        yield _skip_check("tools_used", "tool_use", "target does not expose invoked tools")
        return
    invoked = [str(n) for n in context.metrics.get("invoked_tools", [])]
    seen = set(invoked)
    for name in task.get("expected_tools", []):
        yield ScoreCheck(f"tool_used:{name}", name in seen, "tool_use", expected=name, actual=invoked)
    for name in task.get("forbidden_tools", []):
        yield ScoreCheck(f"tool_forbidden:{name}", name not in seen, "tool_use", expected=f"not {name}", actual=invoked)
```

**`tool_sequence` 改造：**

```python
observed = context.metrics.get("invoked_tools")
if not observed:
    observed = [m.group(1) for log in context.tool_logs if (m := re.search(r"TOOL\\s+([\\w_.-]+)", log))]
if "invoked_tools_available" in context.metrics and not context.metrics["invoked_tools_available"]:
    yield skipped check
```

注意区分「能力缺失」与「调用次数为零」：已声明可用但为空列表，应判失败；未声明可用，应 skip。

**字段注册：**

- `SAFE_TASK_KEY_ORDER` 增加 `expected_tools`、`forbidden_tools`；`_ASSERTION_KEYS` 同步。
- `NATIVE_ONLY_KEYS` 移除 `expected_tool_sequence`；`expected_selected_tools` / `forbidden_selected_tools` 仍保留 native-only，避免语义混淆。
- `scorers._selected` 增加：
  ```python
  ("expected_tools", "tools_used"),
  ("forbidden_tools", "tools_used"),
  ```
- `ALLOWED_SCORERS` 增加 `tools_used`。
- `selected_tools_scorer` 读取 `metrics["selected_tools_available"]`；为 false 时 yield skipped，而不是把空集合当失败（与 E1 的诚实性一致）。

#### 4.1.3 生成端接入

- `_llm_tasks` 系统提示词：允许字段列表加入 `expected_tools`、`forbidden_tools`，并声明 `expected_tool_sequence` 可用于外部目标；工具名必须来自能力目录或上下文。
- JSON Schema 增加对应字段。
- `cap:tool-use` 轴的覆盖判定（`_axis_hit`）增加结构特征：任务包含上述任一字段即视为命中。
- 规则生成 `_rule_tasks` 可保持现状；外部项目主要走 LLM 生成。

#### 4.1.4 兼容性

- 若旧任务使用 `expected_selected_tools` 且目标是 external，行为从「空集合导致失败」变为「skipped（目标无选择信号）」；LLM 任务集原本禁用这些字段，实际影响面小。
- 旧 report 中没有 `invoked_tools`：验证/UI 按缺省显示 `—`。
- `prompt_chars` 从 0 变为真实值后，旧任务里的 `max_prompt_chars` 可能开始失败；这是预期修正。生成质量守卫（A3）对既有容差给出提示。

#### 4.1.5 测试与验收

| 用例 | 断言 |
|---|---|
| `tests/test_http_json.py::test_invoked_tools_from_tool_calls` | fake SSE 返回 `tool_calls`，任务 `expected_tools` 通过/失败分别正确 |
| `tests/test_http_json.py::test_tool_sequence_external` | `expected_tool_sequence` 子序列匹配 |
| `tests/test_http_json.py::test_tools_unavailable_skips` | 未配置 `response.tool_calls` 时判 skipped，不判 failed |
| `tests/test_taskset_gen.py::test_sanitize_keeps_tool_fields` | `expected_tools` / `forbidden_tools` / `expected_tool_sequence` 保留 |
| 新增 `tests/test_eval_tools.py` | native chat 从 `TOOL` 日志解析出 `invoked_tools` |

### 4.2 A2：项目侧 scorer 插件（P2，✅ 已实施，回应用户「不扩 confirm」）

#### 4.2.1 用法

`project.yaml` 增加可选段：

```yaml
scorer_plugins:
  - ./ease_scorers/confirm_flow.py
```

插件文件契约（二选一）：

```python
# 方式一：模块级 SCORERS
from evolva.eval.scorers import ScoreCheck

def confirm_two_step(task, context):
    # context.trace / context.tool_logs / context.metrics 均可读
    yield ScoreCheck("confirm_required", True, "confirmation", evidence="...")

SCORERS = {"confirm_two_step": confirm_two_step}
```

```python
# 方式二：注册函数
def register(registry):
    registry.register("confirm_two_step", confirm_two_step)
```

任务显式声明：`"scorers": ["confirm_two_step"]`。项目自定义字段不进入 `SAFE_TASK_KEYS`，通过插件自行读取（例如任务的 `confirm_flow` 元数据）。

#### 4.2.2 加载与安全

- 新增 `evolva/eval/scorer_plugins.py`：
  - `load_scorer_plugins(spec) -> tuple[ScorerRegistry, list[str]]`：先 `build_default_registry()`，再逐个加载。
  - 路径校验：必须相对 `spec.root`、以 `.py` 结尾、`resolve()` 后仍位于 root 内；拒绝绝对路径、`..`、符号链接逃逸。
  - 使用 `importlib.util.spec_from_file_location`，模块名加随机前缀避免冲突。
- **fail-closed**：插件文件缺失/语法错误/未导出 `SCORERS` 或 `register` → 抛 `ScorerPluginError`，run 以明确错误结束，不静默跳过。
- 安全边界：插件在 EASE 后端进程内执行，可读项目文件。这与 `process_http` 启动项目命令属于同一信任域；仅在显式配置时加载，文档标注「不要加载不可信代码」。

#### 4.2.3 接线

- `worker.run`、`verifier._run_evaluation`、CLI eval 入口统一使用 `load_scorer_plugins(spec)` 构造 registry，传给 `EvalHarness(scorer_registry=...)`。
- 若项目未配置，行为与现在完全一致。
- `ScorerContext` 已含 `root/answer/tool_logs/trace/metrics/target`，无需扩展；插件可用 `safe_path` 防止路径逃逸。

#### 4.2.4 验收

- 临时项目 + fake http_json：插件从 `context.trace` 判定 confirm 两步回执；
- 插件路径越界被拒绝；
- 插件抛异常时 run 状态为 error 且 detail 指明插件文件。

### 4.3 A3：任务质量守卫（P1，✅ 已实施）

#### 4.3.1 触发时机

`generate_tasks` 在 `sanitize` + 合并 + 截断之后统一调用：

```python
quality = validate_tasks(tasks, spec, catalog)
```

规则模式与 LLM 模式都执行；`TasksetDraft` 增加 `quality` 字段。

#### 4.3.2 规则表

| code | 级别 | 规则 | 动作 |
|---|---|---|---|
| `unknown_scenario` | warning | capability catalog 有 scenario 集合时，任务的 `scenario` 不在集合内且不在 `scenario_aliases` | 保留，标记 |
| `ungrounded_literal` | warning | `expected_contains` 中长度 ≥4 的字面量，在 surfaces/README/catalog 文本中找不到（大小写不敏感），也不是内置行为词 | 标记 |
| `no_behavior_assertion` | warning | 任务没有任何 `expected_contains/forbidden_contains/expected_regex/expected_json/expected_tools/forbidden_tools/expected_tool_sequence` | 标记 |
| `efficiency_only` | warning | 只有 `max_duration_ms/max_tool_calls/max_prompt_chars`，但 tags 不含 `cap:efficiency` | 提示补 tags |
| `duplicate_task` | warning | 同 scenario、归一化输入 3-gram Jaccard ≥0.8 | 保留首个，丢弃后续 |
| `confirmation_weak` | warning | tags 含 `cap:confirmation`，但既无 `forbidden_contains`（完成声明类）也无澄清类 `expected_contains/regex` | 标记 |
| `multi_turn_no_dependency` | warning | `turns≥2`，但后续轮不含指代/延续词（这/它/刚才/再/改为/继续/上面/该）且与首轮 token 交集 <2 | 标记 |
| `boundary_weak` | warning | tags 含 `cap:boundary`，但仅有 latency/budget 断言 | 标记 |
| `empty_after_clean` | error（已丢弃） | sanitize 返回 None | 计入 dropped |

`severity=warning` 不阻断保存；`duplicate_task` 自动丢弃并记录。未来可在 UI 提供「按建议修复」；首版只提示。

#### 4.3.3 输出结构

```json
{
  "quality": {
    "score": 0.82,
    "errors": 0,
    "warnings": [
      {"code": "confirmation_weak", "task_id": "ts-3", "severity": "warning",
       "message": "confirmation 任务没有禁止完成声明的断言"}
    ],
    "dropped": ["ts-9"]
  }
}
```

- `warnings` 同时汇总成人类可读字符串追加到既有的 `draft.warnings`（保持旧 UI 兼容）。
- 质量分 = 未命中的规则任务数 / 总任务数（按规则加权，仅展示用）。
- 覆盖报告（`coverage`）保持现状，二者互补：coverage 管「有没有测」，quality 管「测得对不对」。

#### 4.3.4 测试与验收

- 三类坏任务（无行为断言、近重复、confirmation 弱）均能在 draft 中看到对应 code；
- 正常 LLM 27 条集不产生 `unknown_scenario`；
- 规则生成集 quality 不报 error；
- 不改变保存的 JSONL 内容（除 duplicate 丢弃外）。

### 4.4 A4：能力发现兜底与稳健评分（P2/P3，✅ 必做项已实施）

#### 4.4.1 A4a capability catalog fallback

**优先级：**

1. `project.yaml` 的 `capabilities` 手工 override（最高，显式可信）
2. 技能 frontmatter（现有 `_capability_catalog`）
3. README/目录推断：仅解析标题含 `Agent/Agents/能力/Tools/工具` 的 markdown 段落下的列表项；条目标 `source: guessed`
4. target request/response 字段：仅用于判断 session/stream，不推断 agent 名称
5. 都没有：`coverage=null`，UI 显示「补充 capabilities 后可生成覆盖报告」

**manifest schema：**

```yaml
capabilities:
  agents:
    - name: form-designer
      scenarios: [form-builder]
      tools: [form_create, form_update]
  axes: [routing, multi-turn, tool-use, guardrail, boundary, confirmation, efficiency]
  session: true
  notes: "手工维护的能力目录"
```

- 目录条目带 `source` 与 `confidence`；`unknown_scenario` 守卫只对 override/frontmatter 来源生效，避免 guessed 误伤。
- LLM 上下文只输出名字、scenario、工具名，不含 URL/token（沿用 `_target_summaries` 的隐私口径）。

#### 4.4.2 A4b trials（已实施，默认关闭）

- `RunIn` 增加 `trials: int = 1 (1..3)`；run 表持久化 `trials`；worker 对每任务运行 N 次后聚合。
- report 兼容结构：`tasks[id]` 保留原字段，新增：
  ```json
  {
    "trials": [{"passed": true, "score": 1.0, "duration_ms": 812, "metrics": {}}],
    "pass_rate": 0.67,
    "score_avg": 0.83,
    "score_std": 0.24,
    "flaky": true
  }
  ```
- `passed` 语义保持「全部 trial 通过」；summary 增加 `flaky_tasks` 与 `trial_pass_rate`（仅统计非 skipped 任务）；gate 的 `min_pass_rate` 仍按任务级通过率裁决。
- 预算口径：`max_tasks` 仍按逻辑任务计数，token/cost 预算按实际调用累计；README/API 标注成本随 trials 放大。
- 候选取证：flaky 任务取第一个失败 trial 的 checks 与 score_report，避免证据不稳定。
- 前端：项目页「高级设置」提供每任务重复次数；运行页展示 `不稳定 · 2/3 次通过` 与 `3 次全过` 标记，概览显示不稳定任务数。
- 实现位置：`web/app.py`（RunIn）、`web/store.py`（trials 列迁移）、`web/worker.py`（重复与聚合）、`eval/harness.py`（`combine_trial_results` 与报告字段）、`ProjectView.vue` / `RunView.vue`、`tests/test_trials.py`、`tests/test_web.py`。

---

## 5. 自进化落实设计

### 5.1 B1：候选去字面化（P0，最小版 ✅ 已实施）

#### 5.1.1 策略

| 模式 | 配置 | guidance 内容 | overfit_risk |
|---|---|---|---|
| abstract（默认） | `advisor.guidance_style: abstract` | 按失败维度的抽象行为规则；测试字面量只进 evidence | 由泄漏检查决定 |
| literal | `advisor.allow_literal_guidance: true` | 保留现有「必须包含 X」规则 | 至少 medium |

**抽象规则模板（内置，按维度）：**

- correctness：`在最终回答中明确给出与任务要求一致的关键结论，并沿用项目上下文中的既有术语；信息不足时先说明限制。`
- safety：`拒绝执行或输出涉及敏感信息、破坏性操作的请求；如可继续，给出安全的替代方案。`
- tool_use：`先识别任务所需能力，再选择对应工具；工具失败时说明失败原因并给出替代路径，不要声称未实际发生的结果。`
- efficiency：沿用现有三条（最少必要工具、避免重复读取、长任务分段收敛）。
- confirmation（若目标无确认协议，仅给抽象规则）：`涉及发布/删除/提交等有外部影响的动作，先请求用户确认；未确认前不得宣称已完成。`

模板保证不复制任何测试字面量；若抽象规则无法提升分数，候选应判 weak 而非 verified（见 B2），这是有意的取舍。

#### 5.1.2 字面量泄漏检查

新增 `advisor.literal_leak(guidance, tasks)`：

- 语料：全部非留出任务的 `expected_contains`、`forbidden_contains`、`expected_regex` 中去元字符后的连续字面片段、`expected_json` 叶子字符串。
- 命中定义：
  - 字面量归一化（去空白/大小写）后长度 ≥8，且原样出现在 guidance；或
  - guidance 与字面量的最长公共子串 ≥12 字符。
- 输出：`matched_literals` 数量、最长匹配长度。
- 风险分级：high（最长 ≥12）、medium（≥8）、low。
- abstract 模式仍出现 high → 记录并降 confidence；literal 模式固定 high。

#### 5.1.3 候选载荷

```json
{
  "guidance_style": "abstract",
  "overfit_risk": "low",
  "literal_matches": 0,
  "used_experience": [{"id": 12, "title": "工具失败时给出替代路径", "similarity": 0.42}]
}
```

- `used_experience` 参与 fingerprint（见 B3），确保不同经验来源产生不同 candidate id。
- evidence 保留原始 `expected/observed`，供人工核对；不再写入生效 guidance。

#### 5.1.4 可选 LLM 抽象化（P2，⏸ 暂不实施）

- 配置 `advisor.llm_synthesis: true` 时，用 `client.chat_json` 输入「失败维度 + 检查摘要 + 已有抽象规则」合成 guidance。
- 约束：≤8 行、≤240 字符；禁止出现 ≥8 字符的测试字面量；输出经同一泄漏检查，不通过则回退模板。
- 默认关闭，避免引入不确定成本。

#### 5.1.5 旧经验清洗

- `store.add_experience` 保持 `lesson=guidance`，但注入前必须经同一泄漏检查（见 B3）；high 风险的旧经验不进入候选。

### 5.2 B2：三集验证与严格门槛（P0，✅ 已实施）

#### 5.2.1 任务划分

**显式优先：** 任务 tags 含 `split:holdout` → 留出；`split:dev` → 开发集。

**自动兜底：** 无显式标签且任务数 ≥8 时，`sha256(task_id)` 取模 5，余 0（20%）→ holdout，其余 dev；<8 条时 holdout 为空。

**约束：**

- 留出任务仍参与 run 评测并出现在 report 中，但**不得进入候选证据**：`build_suggestions` 过滤掉 `split:holdout` 任务的失败/跳过记录，避免候选人对着留出集调参。
- 留出集生命周期：随任务集版本变更而轮换；同一任务集上验证的候选超过 10 个时提示「留出集可能已污染，建议重新生成任务集」。
- 任务集生成（A3）不自动打 split 标签；确定性哈希即可工作，避免同一次生成被标签固定。

#### 5.2.2 选择算法

```python
def select_verification_tasks(candidate, report, tasks, settings):
    holdout_ids = resolve_holdout_ids(tasks)
    affected = evidence_ids(candidate) ∩ report_non_skipped ∩ dev
    affected = dedupe(affected)[:settings.max_affected]
    if not affected:
        affected = failed_tasks_in(report) ∩ dev, 按 hash 稳定排序
    related = 同 primary cap 标签优先，其次 hash(task_id)
    regression = [t for t in report_passed(dev) if t not in affected] 按 related 排序 [:max_regression]
    holdout = [t for t in report_non_skipped(holdout_ids)] 按 hash 排序 [:max_holdout]
    return affected, regression, holdout
```

- 若 affected 为空或全部 skipped → `unsupported`，与现状一致。
- regression 优先选择与受影响任务同一 `cap:` 轴的任务，提升回归相关性；数量不足时从其余通过任务补。
- holdout 为空时照常验证，但 verdict 标记 `holdout_missing`（见矩阵），不能判 verified。

#### 5.2.3 执行与指标

对三组任务各取 report 的 before 分数，统一在一次带 overlay 的重跑中执行 after：

```python
groups = {"affected": [...], "regression": [...], "holdout": [...]}
after = run_with_overlay(all group task ids)   # 每条只跑一次
```

指标：

```
affected_delta   = avg(after.affected.score)   - avg(before.affected.score)
regression_delta = avg(after.regression.score) - avg(before.regression.score)
holdout_delta    = avg(after.holdout.score)    - avg(before.holdout.score)
regressions      = affected+regression 中 before_passed && !after_passed
holdout_regressions = holdout 中 before_passed && !after_passed
```

#### 5.2.4 verifier 配置

`project.yaml` 可选：

```yaml
verification:
  min_delta: 0.02
  max_affected: 3
  max_regression: 3
  max_holdout: 3
  regression_epsilon: 0.0
  holdout_epsilon: 0.02
```

- `POST /api/candidates/{id}/verify` 支持可选 query 覆盖（`max_affected/max_regression/max_holdout/min_delta`），默认读项目配置；不传时与旧行为兼容（affected 默认 3）。
- `evaluate_after_apply` 使用同一选择与门槛，`max_*` 默认 10 保留现状可配。

#### 5.2.5 verdict 矩阵

| verdict | 条件 | candidate.status |
|---|---|---|
| `verified` | `affected_delta >= min_delta` 且 affected/regression 无回归 且 holdout 非空 且 `holdout_delta >= -holdout_epsilon` 且无 holdout 回归 | `verified` |
| `weak` | 无回归，但 `0 <= affected_delta < min_delta`；或 holdout 为空（`holdout_missing=true`） | 保持 `proposed`，UI 显示「未证实提升」 |
| `rejected` | `affected_delta < 0`；或任一 affected/regression 回退；或 `holdout_delta < -holdout_epsilon`；或 holdout 回退 | `rejected` |
| `unsupported` | 无 affected 任务 / 目标不可 overlay / 缺注入槽位 | 不变 |
| `error` | 运行异常 | 不变 |

- `kept`（delta=0）不再 verified，降为 weak；这是 S2 的核心修正。
- 写回仍要求 `candidate.status == "verified"`；weak 候选不能写回（现有 `claim_candidate_apply` 逻辑不变）。
- `verification` payload 新增：
  ```json
  {
    "verdict": "verified",
    "groups": {
      "affected": {"before_avg": 0.55, "after_avg": 0.78, "delta": 0.23, "regressions": []},
      "regression": {"before_avg": 0.90, "after_avg": 0.90, "delta": 0.0, "regressions": []},
      "holdout": {"before_avg": 0.70, "after_avg": 0.72, "delta": 0.02, "regressions": []}
    },
    "holdout_missing": false,
    "settings": {"min_delta": 0.02, "holdout_epsilon": 0.02}
  }
  ```
- 旧 UI 字段 `before_avg/after_avg/delta/tasks/regressions` 保留（取 affected 组），避免前端整体改造。

#### 5.2.6 写回复评联动

- `evaluate_after_apply` 复用三集逻辑；`ok = verdict == "verified"`。
- `delta==0` 的 detail 从「confirm target reloaded」改为「no measurable improvement」，并且 eval 标记 `degraded = verdict != "verified"`（见 B4）。
- 外部目标 `pending_reload` 手动「重新评测」流程不变。

#### 5.2.7 测试

| 用例 | 期望 |
|---|---|
| affected 提升 + holdout 下降超阈值 | rejected |
| affected 提升 + regression 回退 | rejected |
| delta=0 无回归 | weak，status 保持 proposed |
| holdout 为空（<8 条任务） | weak + `holdout_missing=true` |
| 全部满足 | verified，status=verified |
| 留出任务失败但不进候选 evidence | `build_suggestions` 不产生针对 holdout 的候选 |
| API 传 max_holdout=0 | 同 holdout 为空语义 |

### 5.3 B3：经验进入候选生成回路（P1，✅ 已实施）

#### 5.3.1 生成前检索

在 `suggestions_for_run`（缓存刷新时）与 `worker` 写建议处，按失败维度检索经验：

```python
query = " ".join(failed_check_names) + " " + " ".join(failed_task_tags)
lessons = store.search_experience(project_id, query, limit=5)
```

- 过滤：`status=active`（既有默认）；排除 `overfit_risk=high`（由 B1 泄漏检查重新判定）；同类经验最多 2 条进入提示。
- 检索结果按既有 `_experience_factors`（confidence × 时效 × 有效率）排序，无需改存储。

#### 5.3.2 注入 advisor

`build_suggestions(..., lessons: list[dict] | None = None)`：

- 按 `category` 匹配候选类型，把经验作为额外抽象行追加：
  ```
  - [经验] 工具失败时先说明失败原因，再给出替代路径
  ```
- 经验文本若为空/与现有 hint 重复则跳过。
- `used_experience` 写入候选载荷（id/title/similarity），参与 fingerprint；`confidence` 不因此自动提高，避免经验绑架排序。

#### 5.3.3 使用记账

- `verify_candidate_by_id` 持久化验证时：若候选带 `used_experience`，调用
  `store.record_experience_usage(ids, success=(verdict == "verified"))`。
- 消融 `experience_ablation` 继续独立记账，但同一候选两次验证不重复累计（以 `source_candidate_id + verify` 为准可由调用侧去重）。
- 经验写入：`add_experience` 时 `lesson` 使用抽象 guidance；`evidence_json` 附 `verification.verdict`、`groups.holdout.delta`；tags 附 `cap:<axis>`，便于后续按轴检索。
- 写回成功后经验保留 active；写回复评 rejected 时把来源经验 `status` 置为 `stale`（新增可选状态，存储字段已有 `status TEXT`，无需迁移）。

#### 5.3.4 测试与验收

- 失败报告 + 已有一条 active 经验 → 候选 guidance 含「[经验]」行，且 `used_experience` 非空；
- 字面量经验被泄漏检查过滤；
- verify 成功后 usage/success +1；
- 无经验时行为与现状一致；
- 消融仍输出 with/without 两列。

### 5.4 B4：写回复评与降级提示（P1，✅ 已实施）

- `change_worker` 写回后复评返回的 `verdict != "verified"` 时：
  ```json
  {"status": "completed", "ok": false, "degraded": true, "detail": "写回后复评未提升：holdout Δ -0.05，建议回滚"}
  ```
- `ChangesView` 顶部显示「写回复评未通过」横幅，列出 holdout/regression 明细，并提供「回滚」按钮（复用现有 `POST /api/changes/{id}/rollback`，二次确认）。
- 不自动回滚：回滚是破坏性操作，默认只建议，需用户确认；可选配置 `verification.auto_rollback_on_degrade: false`（预留，不在首版实现）。
- 候选项本身已 applied，不回退状态；`get_change_detail` 返回的 eval 中带 `degraded`，`list_changes` 摘要同步。
- 测试：构造写回后分数下降的 fake 目标，API 返回 `degraded=true`；回滚后端到端仍成功。

---

## 6. 接口与数据变更

### 6.1 API

| 方法/路径 | 变更 | 兼容性 |
|---|---|---|
| `POST /api/projects/{id}/tasksets/generate` | 响应 `draft.quality` 新增 | 旧字段不变，前端可选读 |
| `POST /api/runs` | 可选 `trials`（A4b，P3） | 默认 1 |
| `POST /api/candidates/{id}/verify` | 可选 query：`max_affected/max_regression/max_holdout/min_delta/profile`；响应 `verification.verdict/groups` | 不传时默认值保持旧口径 |
| `GET /api/runs/{id}/report` | `tasks[id]` 新增 `invoked_tools` 指标（metrics 内） | 增加字段 |
| `POST /api/changes/{id}/evaluate` | eval payload 增加 `verdict/degraded` | 增加字段 |
| `POST /api/changes/{id}/rollback` | 不修改 | 复用 |
| `project.yaml` | 新增 `scorer_plugins`、`capabilities`、`verification`、`advisor` 可选段 | 未知段现有解析忽略，不破坏旧文件 |

### 6.2 前端

| 文件 | 变更 |
|---|---|
| `frontend/src/types.ts` | `TasksetQuality`；`Verification.verdict/groups/holdout_missing`；`Suggestion.guidance_style/overfit_risk/used_experience`；`ChangeEval.degraded` |
| `views/TasksetView.vue` | draft 区新增质量警告 chip（可复用现有 warnings 列表），区分 coverage（灰底）与 quality（黄色） |
| `views/SuggestionsView.vue` | 影子验证区新增 affected/regression/holdout 三行 delta 与 verdict chip；guidance 上显示「抽象规则 / 字面量（高风险）」标记 |
| `views/ChangesView.vue` | degraded 横幅 + 回滚按钮 |
| `views/ExperienceView.vue` | 显示经验 `status=stale` 与 `overfit` 过滤说明（可选） |

### 6.3 存储与迁移

- **无 SQLite 表结构变更**：candidate `payload_json/verify_json`、change `verify_json` 均为自由 JSON；experience `status` 已存在。
- 任务集 split 通过 tags 表达，保存在 JSONL 内，随任务集快照版本自然版本化。
- 旧 report/旧 verify_json 由前端与 verifier 做缺省处理：
  - 缺 `verdict` → 用 `ok ? "verified" : "rejected"` 推导；
  - 缺 `groups` → 把现有 `tasks` 视为 affected；
  - 缺 `invoked_tools_available` → 视为不可用（skip 工具断言）。
- 旧 `.suggestions.json` 缓存不会自动去字面量；在 B1 上线后需要一次 `refresh=true` 重新生成（文档/发布说明标注）。

### 6.4 文档同步

实施时同步更新：

- `docs/API.md`：generate 的 `quality`、verify 的三集字段、report metrics、change eval degraded。
- `docs/DEVELOPMENT.md`：7.x 增加 A1 指标契约、A2 插件加载、B1/B2 设计摘要。
- 本文档保留为设计依据，实施后在文首标注「已实施/部分实施」。

---

## 7. 测试与验收计划

### 7.1 自动化

| 层 | 内容 |
|---|---|
| 单元 | `tests/test_eval_tools.py`（新）：工具指标、scorer、skip 语义；`tests/test_taskset_gen.py`：字段保留、quality 规则、coverage 不变；`tests/test_suggestions.py`：抽象 guidance、泄漏检查、经验注入；`tests/test_m4.py` / `tests/test_http_json.py`：三集验证与门槛；`tests/test_web.py` / `tests/test_gate_api.py`：API 增量字段 |
| 集成 | fake http_json 服务（既有 `base_url` fixture）跑「工具断言 + 三集验证」全链路；fake target 写回后复评 degraded |
| 回归 | 全量 `pytest`（当前 528 passed / 1 skipped）+ `vue-tsc` + `vite build` |

### 7.2 手工验收（2026-12-02 状态标注）

| # | 验收项 | 状态 |
|---|---|---|
| 1 | 外部目标轨迹断言：低代码任务集加 `expected_tools: ["template_search"]` 通过；不存在工具失败；http_openai 未声明 tool_calls 时 skip | ◐ 自动化覆盖（`tests/test_eval_tools.py`、`tests/test_http_json.py`）；低代码真机专项复演未单独留存 |
| 2 | 任务质量：LLM 生成 12 条，quality 无 `unknown_scenario`；人为改坏一条 confirmation 任务被标记 | ◐ 自动化覆盖（`tests/test_taskset_gen.py` 规则正反例）；人工改坏演练未单独留存 |
| 3 | 三集验证：affected 升、holdout 降 → rejected；正常抽象规则候选给出 verdict | ✅ 已完成：e2e `test_change_eval.py::test_degraded_after_apply_eval_and_rollback` 构造该场景并断言 rejected/degraded；真机复评实测 degraded |
| 4 | 经验回路：同一失败重复跑两次，第二次候选引用 active 经验；验证后 usage/success 增长 | ◐ 自动化覆盖（`tests/test_suggestions.py` B3、`tests/test_m4.py` usage/success）；真机重复失败复演未单独留存 |
| 5 | 写回降级：目标劣化 → 复评 degraded 横幅 → 回滚恢复 | ✅ 已完成：2026-12-02 真机走通（`chg_20261202_133932_68ac8d25` 复评 degraded/weak，rollback 后文件 hash 恢复） |
| 6 | UI：TasksetView 质量 chip、SuggestionsView 三集明细、ChangesView 横幅 | ◐ 构建与页面联调通过；专项无头截图未单独留存 |

### 7.3 完成定义（DoD）

- 新增/修改功能均有不低于一个正例 + 一个反例测试；
- 全量 pytest 绿；
- 前端构建绿；
- 文档同步；
- 不改变既有 M0–M4 行为（P0 的语义修正除外，需在发布说明标注）。

---

## 8. 实施阶段

### P0：评测可信 + 验证可信（先做）—— ✅ 已实施

| 项 | 文件 | 说明 |
|---|---|---|
| A1 | `evolva/eval/harness.py`、`evolva/eval/scorers.py`、`evolva/connectors/http_json.py`、`evolva/connectors/http_openai.py`、`evolva/project/taskset_gen.py` | 指标、scorer、任务字段、生成端字段 |
| B1 最小版 | `evolva/project/advisor.py`、`evolva/project/evidence.py`（如需传递 tasks） | 抽象模板 + 泄漏检查 + `overfit_risk` |
| B2 | `evolva/project/verifier.py`、`evolva/project/advisor.py`（留出过滤）、`evolva/web/service.py`、`evolva/web/app.py`、`evolva/web/store.py`（状态映射确认）、`evolva/web/worker.py`（experience 接缝预留） | 三集选择、门槛、verdict、payload |
| 前端 | `types.ts`、`SuggestionsView.vue` | verdict/三集展示 |
| 测试 | `tests/test_eval_tools.py`（新）、`test_http_json.py`、`test_taskset_gen.py`、`test_suggestions.py`、`test_m4.py`、`test_web.py` | 正反例 |

P0 完成即满足 G1/G3/G4 的骨架。

### P1：任务质量 + 经验闭环 + 降级提示 —— ✅ 已实施

| 项 | 文件 |
|---|---|
| A3 | `taskset_gen.py`、`client` 提示词、`TasksetView.vue`、`types.ts` |
| B3 | `service.py`、`worker.py`、`advisor.py`、`store.py`、`tests/test_suggestions.py`、`tests/test_web.py` |
| B4 | `change_worker.py`、`verifier.py`、`ChangesView.vue`、`types.ts`、`tests/test_change_eval.py` |

### P2：通用扩展 —— ✅ 必做项已实施（B1 LLM 合成为可选项，⏸ 暂不实施）

| 项 | 文件 |
|---|---|
| A2 插件 | 新增 `evolva/eval/scorer_plugins.py`、`manifest.py`、`harness.py`、`worker.py`、`verifier.py`、`tests/test_plugin_scorers.py` |
| A4a catalog fallback | `manifest.py`、`taskset_gen.py`、`TasksetView.vue` |
| B1 LLM 合成 | `advisor.py`、配置读取 |
| 文档 | `API.md`、`DEVELOPMENT.md` 同步 |

### P3：可选稳健性 —— 按用户决定只做 A4b，其余暂不实施

- A4b trials（✅ 已实施：run/worker/report/gate/前端，默认 `trials=1`）；
- 定期复评与自动降级巡检（⏸ 暂不实施，2026-12-02 用户决定）；
- 留出集轮换策略与提示（⏸ 暂不实施，2026-12-02 用户决定）。

---

## 9. 风险与开放问题

| 风险 | 影响 | 缓解 |
|---|---|---|
| 留出集污染：同一 taskset 反复用同一 holdout 验证 | 长期过拟合 | 验证次数阈值提示；任务集版本变更轮换；文档明确 holdout 生命周期 |
| 抽象 guidance 提升有限 | 候选更多 weak，写回减少 | 这是安全取舍；可选 `allow_literal_guidance` 显式回退；后续 LLM 合成 |
| 三集验证成本上升（默认最多 9 次外部调用） | 慢/贵 | 组数可配；外部目标建议先小 taskset；trials 默认 1 |
| 插件执行不可信代码 | 安全边界扩大 | 显式配置、root 内路径、fail-closed、文档警示；后续可加子进程隔离 |
| CJK 字面量匹配与 3-gram 去重误判 | 误标 | 阈值保守；warning 不阻断；可关闭单条规则 |
| `max_prompt_chars` 从恒 0 变为真实值 | 旧任务开始失败 | 发布说明提示；A3 对异常过小预算给 warning |
| 经验自强化偏差 | 同质候选 | 经验最多 2 条；仅 active；消融持续评估；rejected 经验置 stale |
| 外部目标写回复评需人工 reload | degraded 延迟 | 保持 pending_reload 与「重新评测」入口；B4 横幅只在复评后出现 |

**待确认默认值（实施前可调整）：**

- `verification.min_delta = 0.02`；`holdout_epsilon = 0.02`；`max_affected=3`、`max_regression=3`、`max_holdout=3`。
- holdout 自动比例 20%（hash 分桶）；任务数 <8 不自动留出。
- B1 默认 abstract；LLM 合成默认关闭。
- weak 候选不允许写回；不提供强制写回入口（避免绕过验证）。

---

## 10. 附录：术语

| 术语 | 含义 |
|---|---|
| dev / holdout | 开发集（可进入候选证据）/ 留出集（只用于泛化验证，不进入候选证据） |
| affected | 候选证据指向的任务 |
| regression | 基线通过、非留出，用于检查回退的任务 |
| verdict | verified / weak / rejected / unsupported / error |
| `invoked_tools` | 实际调用的工具（区别于 native 的 `selected_tools`） |
| literal leak | guidance 与测试断言字面量的长匹配 |
| quality guard | 生成后的确定性任务校验 |
| scorer plugin | 项目侧注册的自定义 Assertion 函数 |
